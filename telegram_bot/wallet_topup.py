"""Interactive Telegram wallet top-up flow via unified Toman gateways (Zibal/Zarinpal) and Stars."""

from decimal import Decimal
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.signing import b62_decode, b62_encode
from django.db import connections

from catalog.models import TOMAN_UNIT, USD_CENTS_UNIT
from catalog.selectors import get_storefront_config
from orders.crypto_gateways import (
    MAX_TOPUP_USD_CENTS,
    MIN_TOPUP_USD_CENTS,
    PRESET_TOPUP_USD_CENTS,
    can_topup_usd_wallet,
    clean_topup_usd_cents,
    crypto_topup_checkout_url,
    has_applied_usd_topup_credit,
    is_ccpayment_ready,
    is_cryptobot_ready,
    start_crypto_usd_wallet_topup,
)
from orders.exchange_rates import format_usd_cents
from orders.gateways import get_gateway_runtime_config, has_active_toman_gateway
from orders.models import WalletTopUp
from orders.phone_verification import PhoneVerificationRequired
from orders.services import get_or_update_customer
from orders.wallet import confirmed_toman_balance, confirmed_usd_cents_balance
from orders.wallet_topups import (
    MAX_TOPUP_TOMAN,
    MIN_TOPUP_TOMAN,
    PRESET_TOPUP_AMOUNTS,
    can_topup_wallet,
    can_topup_with_card_to_card,
    can_topup_with_stars,
    clean_topup_toman_amount,
    compute_topup_stars_amount,
    has_applied_topup_credit,
    start_stars_wallet_topup,
    start_toman_wallet_topup,
    wallet_topup_checkout_url,
)
from .catalog import (
    ACCOUNT,
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    _button,
    _message,
    _number,
    _text_length,
    render_zibal_notice,
)
from .gateway_checkout import StarsInvoiceEnvelope


PREFIX = "catalog:wt:"
OPEN_CALLBACK = PREFIX + "open"
CHANGE_AMOUNT_CALLBACK = PREFIX + "chg"
FROM_SUMMARY_PREFIX = PREFIX + "from:"
CUSTOM_CALLBACK = PREFIX + "custom"
AMOUNT_PREFIX = PREFIX + "amt:"
PAY_TOMAN_PREFIX = PREFIX + "payt:"
PAY_STARS_PREFIX = PREFIX + "pays:"
PAY_C2C_PREFIX = PREFIX + "payc:"
CHECK_PREFIX = PREFIX + "chk:"

USD_PREFIX = "catalog:wtu:"
USD_OPEN_CALLBACK = USD_PREFIX + "open"
USD_CHANGE_AMOUNT_CALLBACK = USD_PREFIX + "chg"
USD_FROM_SUMMARY_PREFIX = USD_PREFIX + "from:"
USD_CUSTOM_CALLBACK = USD_PREFIX + "custom"
USD_AMOUNT_PREFIX = USD_PREFIX + "amt:"
PAY_CRYPTOBOT_PREFIX = USD_PREFIX + "paycb:"
PAY_CCPAYMENT_PREFIX = USD_PREFIX + "payccp:"
USD_CHECK_PREFIX = USD_PREFIX + "chk:"

PRIVATE_NOTICE = "شارژ کیف‌پول فقط در گفت‌وگوی خصوصی خودتان با ربات امکان‌پذیر است."
STALE_NOTICE = "این فرم شارژ منقضی شده است. دوباره از بخش حساب من اقدام کنید."
STATE_TTL = 3600
_B62_RE = re.compile(r"[0-9A-Za-z]{1,11}")


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-topup:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))
    cache.delete(pending_usd_input_key(bot_id, chat_id))


def pending_usd_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-usd-topup:input:{bot_id}:{chat_id}"


def _back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-topup:back:{bot_id}:{telegram_id}:{message_id}"


def set_return_target(bot_id: int, telegram_id: int, message_id: int, callback_data: str) -> None:
    cache.set(_back_key(bot_id, telegram_id, message_id), callback_data, STATE_TTL)


def get_return_target(bot_id: int, telegram_id: int, message_id: int) -> str:
    saved = cache.get(_back_key(bot_id, telegram_id, message_id))
    return saved if isinstance(saved, str) and saved else ACCOUNT


def _decode_b62_int(raw: str, *, max_val: int) -> int | None:
    if not _B62_RE.fullmatch(raw):
        return None
    val = b62_decode(raw)
    return val if 0 < val <= max_val else None


def render_amount_picker_menu(
    *,
    balance: Decimal,
    back_callback: str,
    suggested_shortage: int | None = None,
) -> CatalogMenu:
    title = "➕ شارژ کیف‌پول فروشگاه"
    details = (
        f"👛 اعتبار فعلی شما · {_number(balance)} {TOMAN_UNIT}\n\n"
        f"مبلغ مورد نظر برای افزایش اعتبار کیف‌پول را انتخاب کنید یا مبلغ دلخواه خود را وارد نمایید:"
    )
    rows: list[list[InlineKeyboardButton]] = []

    if suggested_shortage is not None and suggested_shortage > 0:
        recommended = max(MIN_TOPUP_TOMAN, min(MAX_TOPUP_TOMAN, int(suggested_shortage)))
        shortage_label = (
            f"⚡ تکمیل کسری خرید ({_number(recommended)} {TOMAN_UNIT})"
            if recommended == suggested_shortage
            else f"⚡ حداقل شارژ تکمیل کسری ({_number(recommended)} {TOMAN_UNIT})"
        )
        rows.append([
            InlineKeyboardButton(
                text=shortage_label,
                callback_data=f"{AMOUNT_PREFIX}{b62_encode(recommended)}",
            )
        ])

    preset_buttons = [
        InlineKeyboardButton(
            text=f"➕ {_number(amt)} {TOMAN_UNIT}",
            callback_data=f"{AMOUNT_PREFIX}{b62_encode(amt)}",
        )
        for amt in PRESET_TOPUP_AMOUNTS
    ]
    for idx in range(0, len(preset_buttons), 2):
        rows.append(preset_buttons[idx: idx + 2])

    rows.append([InlineKeyboardButton(text="✍️ وارد کردن مبلغ دلخواه", callback_data=CUSTOM_CALLBACK)])
    if can_topup_usd_wallet():
        rows.append([InlineKeyboardButton(text="💵 شارژ کیف‌پول دلاری (با کریپتو)", callback_data=USD_OPEN_CALLBACK)])
    rows.append([_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, details), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_custom_amount_prompt(*, back_callback: str, error_notice: str = "") -> CatalogMenu:
    title = "✍️ مبلغ دلخواه شارژ کیف‌پول"
    prompt = (
        f"مبلغ مورد نظر خود را به تومان (بین {_number(MIN_TOPUP_TOMAN)} تا {_number(MAX_TOPUP_TOMAN)} {TOMAN_UNIT}) "
        f"به‌صورت عدد در همین گفت‌وگو بفرستید:"
    )
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[_button("↩️ انصراف و بازگشت", CHANGE_AMOUNT_CALLBACK), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_topup_channel_menu(
    *,
    amount: Decimal,
    balance: Decimal,
    back_callback: str,
) -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    toman_ready = has_active_toman_gateway(cfg)
    stars_amount = compute_topup_stars_amount(amount, cfg)
    c2c_ready = can_topup_with_card_to_card(amount, cfg)
    if not get_storefront_config().store_credit_enabled or (not toman_ready and stars_amount is None and not c2c_ready):
        return render_zibal_notice("شارژ آنلاین کیف‌پول در حال حاضر فعال نیست.", back_callback)

    after_balance = balance + amount
    title = "➕ انتخاب روش پرداخت شارژ کیف‌پول"
    details = (
        f"مبلغ شارژ · {_number(amount)} {TOMAN_UNIT}\n"
        f"اعتبار فعلی · {_number(balance)} {TOMAN_UNIT}\n"
        f"اعتبار پس از شارژ · {_number(after_balance)} {TOMAN_UNIT}"
    )
    guide = "روش پرداخت مورد نظر خود را انتخاب کنید:"

    encoded_amt = b62_encode(int(amount))
    rows: list[list[InlineKeyboardButton]] = []
    if toman_ready:
        rows.append([
            InlineKeyboardButton(
                text=f"💳 پرداخت آنلاین تومانی ({_number(amount)} {TOMAN_UNIT})",
                callback_data=f"{PAY_TOMAN_PREFIX}{encoded_amt}",
            )
        ])
    if stars_amount is not None:
        rows.append([
            InlineKeyboardButton(
                text=f"⭐ پرداخت با استارز ({_number(stars_amount)} ⭐)",
                callback_data=f"{PAY_STARS_PREFIX}{encoded_amt}",
            )
        ])
    if c2c_ready:
        rows.append([
            InlineKeyboardButton(
                text=f"💳 کارت‌به‌کارت بانکی ({_number(amount)} {TOMAN_UNIT})",
                callback_data=f"{PAY_C2C_PREFIX}{encoded_amt}",
            )
        ])
    rows.append([InlineKeyboardButton(text="🔄 تغییر مبلغ شارژ", callback_data=CHANGE_AMOUNT_CALLBACK)])
    rows.append([_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_topup_menu_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    """Fast DB-only menu steps (opening amount picker, custom prompt, or payment method screen)."""
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    if not can_topup_wallet():
        back = get_return_target(bot_id, user.id, message_id)
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("شارژ آنلاین کیف‌پول در حال حاضر فعال نیست.", back)

    balance = confirmed_toman_balance(customer.pk)

    if data == OPEN_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        set_return_target(bot_id, user.id, message_id, ACCOUNT)
        return render_amount_picker_menu(balance=balance, back_callback=ACCOUNT)

    if data == CHANGE_AMOUNT_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        back = get_return_target(bot_id, user.id, message_id)
        return render_amount_picker_menu(balance=balance, back_callback=back)

    if data.startswith(FROM_SUMMARY_PREFIX):
        clear_pending_input(bot_id, chat_id)
        shortage = _decode_b62_int(data[len(FROM_SUMMARY_PREFIX):], max_val=10**12)
        back = get_return_target(bot_id, user.id, message_id)
        return render_amount_picker_menu(
            balance=balance,
            back_callback=back,
            suggested_shortage=shortage,
        )

    if data == CUSTOM_CALLBACK:
        back = get_return_target(bot_id, user.id, message_id)
        cache.set(pending_input_key(bot_id, chat_id), (message_id, back), STATE_TTL)
        return render_custom_amount_prompt(back_callback=back)

    if data.startswith(AMOUNT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_amount = _decode_b62_int(data[len(AMOUNT_PREFIX):], max_val=MAX_TOPUP_TOMAN)
        back = get_return_target(bot_id, user.id, message_id)
        if raw_amount is None or raw_amount < MIN_TOPUP_TOMAN:
            return render_zibal_notice(STALE_NOTICE, back)
        return render_topup_channel_menu(
            amount=Decimal(raw_amount),
            balance=balance,
            back_callback=back,
        )

    return render_zibal_notice(STALE_NOTICE, ACCOUNT)


def apply_typed_topup_amount(
    raw_text: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    back_callback: str,
) -> CatalogMenu:
    set_return_target(bot_id, user.id, target_message_id, back_callback)
    if not can_topup_wallet():
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("شارژ آنلاین کیف‌پول در حال حاضر فعال نیست.", back_callback)
    try:
        cleaned_amount = clean_topup_toman_amount(raw_text)
    except ValidationError as exc:
        return render_custom_amount_prompt(
            back_callback=back_callback,
            error_notice=" ".join(exc.messages),
        )

    clear_pending_input(bot_id, chat_id)
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    balance = confirmed_toman_balance(customer.pk)
    return render_topup_channel_menu(
        amount=cleaned_amount,
        balance=balance,
        back_callback=back_callback,
    )


def _render_toman_topup_invoice_menu(topup: WalletTopUp, url: str, back_callback: str) -> CatalogMenu:
    title = "💳 پرداخت آنلاین شارژ کیف‌پول"
    details = (
        f"شمارهٔ تراکنش · {topup.number}\n"
        f"مبلغ شارژ · {_number(topup.credit_amount)} {topup.credit_unit}"
    )
    check_cb = f"{CHECK_PREFIX}{b62_encode(topup.pk)}"
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    if url:
        guide = "وارد درگاه بانکی شوید و پرداخت را تکمیل کنید. بلافاصله پس از بازگشت از درگاه، اعتبار کیف‌پول شما افزایش می‌یابد."
        rows = [
            [InlineKeyboardButton(text=f"💳 ورود به درگاه پرداخت ({_number(topup.credit_amount)} {topup.credit_unit})", url=url)],
            [_button("🔄 بررسی وضعیت شارژ", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    else:
        guide = "وضعیت این درخواست پرداخت در حال بررسی است. کمی بعد وضعیت شارژ را بررسی کنید."
        rows = [
            [_button("🔄 بررسی وضعیت شارژ", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    return CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def prepare_toman_topup_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> CatalogMenu:
    """Create/reuse Toman wallet top-up outside the catalog pool (random Zibal/Zarinpal + failover)."""
    try:
        back_cb = get_return_target(bot_id, user.id, message_id)
        raw_amount = _decode_b62_int(data[len(PAY_TOMAN_PREFIX):], max_val=MAX_TOPUP_TOMAN)
        if raw_amount is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        topup, url = start_toman_wallet_topup(customer=customer, amount=Decimal(raw_amount))
        return _render_toman_topup_invoice_menu(topup, url, back_cb)
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        resume_cb = (
            f"{AMOUNT_PREFIX}{b62_encode(int(raw_amount))}"
            if ("raw_amount" in locals() and raw_amount is not None)
            else get_return_target(bot_id, user.id, message_id)
        )
        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=resume_cb,
            reason_text=" ".join(exc.messages),
        )
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), get_return_target(bot_id, user.id, message_id))
    except ImproperlyConfigured:
        return render_zibal_notice("تنظیمات فنی درگاه پرداخت کامل نیست.", HOME)
    finally:
        connections.close_all()


def prepare_stars_topup_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> StarsInvoiceEnvelope | CatalogMenu:
    try:
        back_cb = get_return_target(bot_id, user.id, message_id)
        raw_amount = _decode_b62_int(data[len(PAY_STARS_PREFIX):], max_val=MAX_TOPUP_TOMAN)
        if raw_amount is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        topup, payload = start_stars_wallet_topup(
            bot_id=bot_id,
            customer=customer,
            amount=Decimal(raw_amount),
        )
        stars_amount = int(topup.expected_amount)
        title = "⭐ صورتحساب شارژ کیف‌پول ارسال شد"
        details = (
            f"شمارهٔ تراکنش · {topup.number}\n"
            f"مبلغ شارژ کیف‌پول · {_number(topup.credit_amount)} {topup.credit_unit}\n"
            f"مبلغ قابل پرداخت · {_number(stars_amount)} ⭐"
        )
        guide = "صورتحساب استارز در پیام پایین ارسال شد. پس از پرداخت، کیف‌پول شما بلافاصله شارژ می‌شود."
        check_cb = f"{CHECK_PREFIX}{b62_encode(topup.pk)}"
        rows = [
            [_button("🔄 بررسی وضعیت شارژ", check_cb)],
            [_button("↩️ بازگشت", back_cb), _button(HOME_LABEL, HOME)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        menu = CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])
        return StarsInvoiceEnvelope(
            menu=menu,
            title="شارژ کیف‌پول فروشگاه",
            description=f"افزایش اعتبار کیف‌پول به مبلغ {_number(topup.credit_amount)} {topup.credit_unit} · تراکنش {topup.number}",
            payload=payload,
            stars_amount=stars_amount,
            price_label=f"شارژ {_number(topup.credit_amount)} {topup.credit_unit}",
        )
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        resume_cb = (
            f"{AMOUNT_PREFIX}{b62_encode(int(raw_amount))}"
            if ("raw_amount" in locals() and raw_amount is not None)
            else get_return_target(bot_id, user.id, message_id)
        )
        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=resume_cb,
            reason_text=" ".join(exc.messages),
        )
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), get_return_target(bot_id, user.id, message_id))
    finally:
        connections.close_all()


def check_topup_status_sync(data: str, *, user: User, bot_id: int, message_id: int) -> CatalogMenu:
    try:
        back_cb = get_return_target(bot_id, user.id, message_id)
        topup_id = _decode_b62_int(data[len(CHECK_PREFIX):], max_val=MAX_OBJECT_ID)
        if topup_id is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)
        topup = (
            WalletTopUp.objects.select_related("customer")
            .filter(pk=topup_id, customer__telegram_id=user.id)
            .first()
        )
        if topup is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)

        if not has_applied_topup_credit(topup):
            from orders.auto_reconcile import auto_reconcile_topup_if_needed

            reconciled_topup = auto_reconcile_topup_if_needed(topup.pk)
            if reconciled_topup is not None:
                topup = reconciled_topup

        if has_applied_topup_credit(topup):
            balance = confirmed_toman_balance(topup.customer_id)
            title = "✅ کیف‌پول شما با موفقیت شارژ شد"
            body = (
                f"شمارهٔ تراکنش · {topup.number}\n"
                f"مبلغ افزوده‌شده · {_number(topup.credit_amount)} {topup.credit_unit}\n"
                f"👛 اعتبار فعلی کیف‌پول · {_number(balance)} {TOMAN_UNIT}"
            )
            back_label = "↩️ ادامهٔ خرید" if back_cb != ACCOUNT else "👤 بازگشت به حساب من"
            rows = [[_button(back_label, back_cb)], [_button(HOME_LABEL, HOME)]]
            bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
            return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

        url = wallet_topup_checkout_url(topup)
        if url:
            return _render_toman_topup_invoice_menu(topup, url, back_cb)

        if topup.status == WalletTopUp.Status.FAILED:
            state = "این تلاش شارژ ناموفق یا لغو شده است."
        elif topup.status == WalletTopUp.Status.REVIEW:
            state = "در حال بررسی مالی"
        else:
            state = "در انتظار تکمیل پرداخت"
        return render_zibal_notice(f"شمارهٔ تراکنش · {topup.number}\nوضعیت · {state}", back_cb)
    finally:
        connections.close_all()


# ---------------------------------------------------------------------------
# Independent USD Crypto Wallet Top-Up Flow (CryptoBot & CCPayment)
# ---------------------------------------------------------------------------


def render_usd_amount_picker_menu(
    *,
    usd_balance_cents: int,
    back_callback: str,
    suggested_shortage_cents: int | None = None,
) -> CatalogMenu:
    title = "💵 شارژ کیف‌پول دلاری (کریپتو)"
    details = (
        f"👛 موجودی کیف‌پول دلاری شما · {format_usd_cents(usd_balance_cents)}\n"
        "ℹ️ موجودی دلاری مستقل از موجودی تومانی است و با آن می‌توانید محصولات را با قیمت پایهٔ دلاری (بدون ضریب تومانی) خریداری کنید.\n\n"
        "مبلغ مورد نظر برای شارژ کیف‌پول دلاری را انتخاب کنید:"
    )
    rows: list[list[InlineKeyboardButton]] = []

    if suggested_shortage_cents is not None and suggested_shortage_cents > 0:
        recommended = max(MIN_TOPUP_USD_CENTS, min(MAX_TOPUP_USD_CENTS, int(suggested_shortage_cents)))
        short_lbl = format_usd_cents(recommended, include_persian_unit=False)
        rows.append([
            InlineKeyboardButton(
                text=f"⚡ تکمیل کسری دلاری ({short_lbl})",
                callback_data=f"{USD_AMOUNT_PREFIX}{b62_encode(recommended)}",
            )
        ])

    preset_buttons = [
        InlineKeyboardButton(
            text=f"➕ {format_usd_cents(cents, include_persian_unit=False)}",
            callback_data=f"{USD_AMOUNT_PREFIX}{b62_encode(cents)}",
        )
        for cents in PRESET_TOPUP_USD_CENTS
    ]
    for idx in range(0, len(preset_buttons), 2):
        rows.append(preset_buttons[idx: idx + 2])

    rows.append([InlineKeyboardButton(text="✍️ وارد کردن مبلغ دلاری دلخواه ($)", callback_data=USD_CUSTOM_CALLBACK)])
    if can_topup_wallet():
        rows.append([InlineKeyboardButton(text="💳 شارژ کیف‌پول تومانی", callback_data=OPEN_CALLBACK)])
    rows.append([_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, details), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_usd_custom_amount_prompt(*, back_callback: str, error_notice: str = "") -> CatalogMenu:
    title = "✍️ مبلغ دلخواه شارژ کیف‌پول دلاری"
    prompt = (
        f"مبلغ مورد نظر خود را به دلار (بین {format_usd_cents(MIN_TOPUP_USD_CENTS, include_persian_unit=False)} "
        f"تا {format_usd_cents(MAX_TOPUP_USD_CENTS, include_persian_unit=False)} — مثلاً 10 یا 12.50) در همین گفت‌وگو بفرستید:"
    )
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[_button("↩️ انصراف و بازگشت", USD_CHANGE_AMOUNT_CALLBACK), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_usd_topup_channel_menu(
    *,
    amount_cents: int,
    usd_balance_cents: int,
    back_callback: str,
) -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    cb_ok = cfg.cryptobot_enabled and is_cryptobot_ready(cfg)
    ccp_ok = cfg.ccpayment_enabled and is_ccpayment_ready(cfg)
    if not get_storefront_config().store_credit_enabled or (not cb_ok and not ccp_ok):
        return render_zibal_notice("شارژ کریپتویی کیف‌پول دلاری در حال حاضر فعال نیست.", back_callback)

    after_cents = usd_balance_cents + amount_cents
    title = "💵 انتخاب درگاه کریپتو برای شارژ کیف‌پول دلاری"
    details = (
        f"مبلغ شارژ دلاری · {format_usd_cents(amount_cents)}\n"
        f"موجودی دلاری فعلی · {format_usd_cents(usd_balance_cents)}\n"
        f"موجودی دلاری پس از شارژ · {format_usd_cents(after_cents)}"
    )
    guide = "درگاه کریپتوی مورد نظر خود را انتخاب کنید:"

    encoded_cents = b62_encode(int(amount_cents))
    usd_short = format_usd_cents(amount_cents, include_persian_unit=False)
    rows: list[list[InlineKeyboardButton]] = []
    if cb_ok:
        rows.append([
            InlineKeyboardButton(
                text=f"💎 پرداخت با CryptoBot تلگرام ({usd_short})",
                callback_data=f"{PAY_CRYPTOBOT_PREFIX}{encoded_cents}",
            )
        ])
    if ccp_ok:
        rows.append([
            InlineKeyboardButton(
                text=f"🪙 پرداخت با درگاه CCPayment ({usd_short})",
                callback_data=f"{PAY_CCPAYMENT_PREFIX}{encoded_cents}",
            )
        ])
    rows.append([InlineKeyboardButton(text="🔄 تغییر مبلغ دلاری", callback_data=USD_CHANGE_AMOUNT_CALLBACK)])
    rows.append([_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_usd_topup_menu_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    if not can_topup_usd_wallet():
        back = get_return_target(bot_id, user.id, message_id)
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("شارژ کریپتویی کیف‌پول دلاری در حال حاضر غیرفعال است.", back)

    usd_bal = confirmed_usd_cents_balance(customer.pk)

    if data == USD_OPEN_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        set_return_target(bot_id, user.id, message_id, ACCOUNT)
        return render_usd_amount_picker_menu(usd_balance_cents=usd_bal, back_callback=ACCOUNT)

    if data == USD_CHANGE_AMOUNT_CALLBACK:
        clear_pending_input(bot_id, chat_id)
        back = get_return_target(bot_id, user.id, message_id)
        return render_usd_amount_picker_menu(usd_balance_cents=usd_bal, back_callback=back)

    if data.startswith(USD_FROM_SUMMARY_PREFIX):
        clear_pending_input(bot_id, chat_id)
        shortage_cents = _decode_b62_int(data[len(USD_FROM_SUMMARY_PREFIX):], max_val=MAX_TOPUP_USD_CENTS)
        back = get_return_target(bot_id, user.id, message_id)
        return render_usd_amount_picker_menu(
            usd_balance_cents=usd_bal,
            back_callback=back,
            suggested_shortage_cents=shortage_cents,
        )

    if data == USD_CUSTOM_CALLBACK:
        back = get_return_target(bot_id, user.id, message_id)
        cache.delete(pending_input_key(bot_id, chat_id))
        cache.set(pending_usd_input_key(bot_id, chat_id), (message_id, back), STATE_TTL)
        return render_usd_custom_amount_prompt(back_callback=back)

    if data.startswith(USD_AMOUNT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_cents = _decode_b62_int(data[len(USD_AMOUNT_PREFIX):], max_val=MAX_TOPUP_USD_CENTS)
        back = get_return_target(bot_id, user.id, message_id)
        if raw_cents is None or raw_cents < MIN_TOPUP_USD_CENTS:
            return render_zibal_notice(STALE_NOTICE, back)
        return render_usd_topup_channel_menu(
            amount_cents=raw_cents,
            usd_balance_cents=usd_bal,
            back_callback=back,
        )

    return render_zibal_notice(STALE_NOTICE, ACCOUNT)


def apply_typed_usd_topup_amount(
    raw_text: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    back_callback: str,
) -> CatalogMenu:
    set_return_target(bot_id, user.id, target_message_id, back_callback)
    if not can_topup_usd_wallet():
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("شارژ کریپتویی کیف‌پول دلاری در حال حاضر غیرفعال است.", back_callback)
    try:
        cleaned_cents = clean_topup_usd_cents(raw_text)
    except ValidationError as exc:
        return render_usd_custom_amount_prompt(
            back_callback=back_callback,
            error_notice=" ".join(exc.messages),
        )

    clear_pending_input(bot_id, chat_id)
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    usd_bal = confirmed_usd_cents_balance(customer.pk)
    return render_usd_topup_channel_menu(
        amount_cents=cleaned_cents,
        usd_balance_cents=usd_bal,
        back_callback=back_callback,
    )


def _render_crypto_topup_invoice_menu(topup: WalletTopUp, url: str, back_callback: str) -> CatalogMenu:
    prov_lbl = "CryptoBot (@CryptoBot)" if topup.provider == "cryptobot" else "CCPayment"
    title = f"💵 پرداخت کریپتو — شارژ کیف‌پول دلاری ({prov_lbl})"
    details = (
        f"شمارهٔ تراکنش · {topup.number}\n"
        f"مبلغ شارژ کیف‌پول دلاری · {format_usd_cents(topup.credit_amount)}"
    )
    check_cb = f"{USD_CHECK_PREFIX}{b62_encode(topup.pk)}"
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    usd_short = format_usd_cents(topup.credit_amount, include_persian_unit=False)
    if url:
        icon = "💎" if topup.provider == "cryptobot" else "🪙"
        guide = "روی دکمهٔ پرداخت کریپتو بزنید و تراکنش را تکمیل کنید. پس از پرداخت، موجودی دلاری کیف‌پول شما بلافاصله افزایش می‌یابد."
        rows = [
            [InlineKeyboardButton(text=f"{icon} پرداخت با {prov_lbl} ({usd_short})", url=url)],
            [_button("🔄 بررسی وضعیت شارژ", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    else:
        guide = "وضعیت این درخواست شارژ کریپتو در حال بررسی است. کمی بعد وضعیت شارژ را بررسی کنید."
        rows = [
            [_button("🔄 بررسی وضعیت شارژ", check_cb)],
            [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
        ]
    return CatalogMenu(_message(title, details, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def prepare_crypto_usd_topup_sync(
    data: str,
    *,
    provider: str,
    user: User,
    bot_id: int,
    message_id: int,
) -> CatalogMenu:
    try:
        back_cb = get_return_target(bot_id, user.id, message_id)
        prefix = PAY_CRYPTOBOT_PREFIX if provider == "cryptobot" else PAY_CCPAYMENT_PREFIX
        raw_cents = _decode_b62_int(data[len(prefix):], max_val=MAX_TOPUP_USD_CENTS)
        if raw_cents is None or raw_cents < MIN_TOPUP_USD_CENTS:
            return render_zibal_notice(STALE_NOTICE, back_cb)
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        amount_usd_dec = (Decimal(raw_cents) / Decimal(100)).quantize(Decimal("0.01"))
        topup, url = start_crypto_usd_wallet_topup(
            customer=customer,
            amount_usd=amount_usd_dec,
            provider=provider,
        )
        return _render_crypto_topup_invoice_menu(topup, url, back_cb)
    except PhoneVerificationRequired as exc:
        from . import phone_verification_bot

        resume_cb = (
            f"{USD_AMOUNT_PREFIX}{b62_encode(int(raw_cents))}"
            if ("raw_cents" in locals() and raw_cents is not None)
            else get_return_target(bot_id, user.id, message_id)
        )
        return phone_verification_bot.build_phone_verification_prompt_envelope(
            bot_id=bot_id,
            chat_id=user.id,
            target_message_id=message_id,
            resume_callback=resume_cb,
            reason_text=" ".join(exc.messages),
        )
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), get_return_target(bot_id, user.id, message_id))
    except ImproperlyConfigured:
        return render_zibal_notice("تنظیمات کلید API درگاه کریپتو کامل نیست.", HOME)
    finally:
        connections.close_all()


def check_usd_topup_status_sync(data: str, *, user: User, bot_id: int, message_id: int) -> CatalogMenu:
    try:
        back_cb = get_return_target(bot_id, user.id, message_id)
        topup_id = _decode_b62_int(data[len(USD_CHECK_PREFIX):], max_val=MAX_OBJECT_ID)
        if topup_id is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)
        topup = (
            WalletTopUp.objects.select_related("customer")
            .filter(pk=topup_id, customer__telegram_id=user.id, credit_unit=USD_CENTS_UNIT)
            .first()
        )
        if topup is None:
            return render_zibal_notice(STALE_NOTICE, back_cb)

        if not has_applied_usd_topup_credit(topup):
            from orders.auto_reconcile import auto_reconcile_topup_if_needed

            reconciled_topup = auto_reconcile_topup_if_needed(topup.pk)
            if reconciled_topup is not None:
                topup = reconciled_topup

        if has_applied_usd_topup_credit(topup):
            usd_bal = confirmed_usd_cents_balance(topup.customer_id)
            title = "✅ کیف‌پول دلاری شما با موفقیت شارژ شد"
            body = (
                f"شمارهٔ تراکنش · {topup.number}\n"
                f"مبلغ افزوده‌شده · {format_usd_cents(topup.credit_amount)}\n"
                f"👛 موجودی فعلی کیف‌پول دلاری · {format_usd_cents(usd_bal)}"
            )
            back_label = "↩️ ادامهٔ خرید" if back_cb != ACCOUNT else "👤 بازگشت به حساب من"
            rows = [[_button(back_label, back_cb)], [_button(HOME_LABEL, HOME)]]
            bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
            return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

        url = crypto_topup_checkout_url(topup)
        if url:
            return _render_crypto_topup_invoice_menu(topup, url, back_cb)

        if topup.status == WalletTopUp.Status.FAILED:
            state = "این فاکتور شارژ دلاری منقضی یا لغو شده است."
        elif topup.status == WalletTopUp.Status.REVIEW:
            state = "در حال بررسی مالی"
        else:
            state = "در انتظار تکمیل پرداخت کریپتو"
        return render_zibal_notice(f"شمارهٔ تراکنش · {topup.number}\nوضعیت · {state}", back_cb)
    finally:
        connections.close_all()
