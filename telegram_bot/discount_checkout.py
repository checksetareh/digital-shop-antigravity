"""Interactive Telegram discount code prompt, live validation, and removal on plan summaries."""

from dataclasses import replace

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.signing import b62_decode, b62_encode

from decimal import Decimal

from catalog import selectors
from catalog.models import TOMAN_UNIT
from orders.discounts import DiscountQuote, preview_discount_for_plan
from orders.models import Customer
from orders.services import get_or_update_customer
from orders.vip import AutomaticVipQuote, evaluate_automatic_vip_discount
from . import quantity_checkout
from .catalog import (
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    _button,
    _message,
    _number,
    _text_length,
    render_menu,
    render_zibal_notice,
)


PREFIX = "catalog:d:"
ASK_PREFIX = PREFIX + "ask:"
CLEAR_PREFIX = PREFIX + "clr:"
PRIVATE_NOTICE = "ثبت کد تخفیف فقط در گفت‌وگوی خصوصی خودتان با ربات مجاز است."
STALE_NOTICE = "این فرم کد تخفیف منقضی شده است. پلن مورد نظر را دوباره باز کنید."
COUPON_TTL = 3600


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-coupon:input:{bot_id}:{chat_id}"


def active_coupon_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-coupon:active:{bot_id}:{telegram_id}:{message_id}"


def summary_back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-coupon:back:{bot_id}:{telegram_id}:{message_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def clear_active_coupon(bot_id: int, telegram_id: int, message_id: int) -> None:
    cache.delete(active_coupon_key(bot_id, telegram_id, message_id))


def _parse_plan_id(data: str, prefix: str) -> int | None:
    if not data.startswith(prefix):
        return None
    token = data[len(prefix):]
    if not token or len(token) > 11 or not token.isalnum():
        return None
    plan_id = b62_decode(token)
    return plan_id if 0 < plan_id <= MAX_OBJECT_ID else None


def coupon_prompt(cancel_callback: str, *, error_message: str = "") -> CatalogMenu:
    title = "🏷️ ثبت کد تخفیف"
    instruction = "کد تخفیف خود را در همین گفت‌وگو بنویسید و ارسال کنید."
    if error_message:
        body = f"❌ {error_message}\n\nکد تخفیف دیگری وارد کنید یا به خلاصهٔ پلن برگردید."
    else:
        body = instruction
    text = _message(title, body)
    rows = [[_button("↩️ انصراف و بازگشت", cancel_callback), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def get_active_discount_quote(
    *,
    bot_id: int,
    user: User,
    message_id: int,
    plan_id: int,
    quantity: int = 1,
) -> tuple[DiscountQuote | None, str]:
    saved = cache.get(active_coupon_key(bot_id, user.id, message_id))
    if not saved or saved[0] != plan_id:
        return None, ""
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    try:
        quote = preview_discount_for_plan(
            raw_code=saved[1],
            customer=customer,
            plan_id=plan_id,
            quantity=max(1, int(quantity)),
        )
    except ValidationError as exc:
        clear_active_coupon(bot_id, user.id, message_id)
        return None, f"کد تخفیف قبلی دیگر معتبر نیست: {' '.join(exc.messages)}"
    return quote, ""


def get_vip_quote_for_telegram_user(telegram_id: int, base_price: Decimal) -> AutomaticVipQuote:
    customer = Customer.objects.filter(telegram_id=telegram_id).first()
    return evaluate_automatic_vip_discount(customer=customer, base_price=base_price)


def decorate_summary_with_discount(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    quantity: int = 1,
    flash_notice: str = "",
) -> tuple[CatalogMenu, DiscountQuote | None]:
    selection = menu.selection
    if selection is None or not selection.is_purchasable or selection.price <= 0:
        return menu, None
    if selection.quoted_price is not None and selection.price != selection.quoted_price:
        return menu, None

    qty = max(1, int(quantity))
    gross_price = selection.price * qty
    cache.set(summary_back_key(bot_id, user.id, message_id), summary_callback, COUPON_TTL)
    vip_quote = get_vip_quote_for_telegram_user(user.id, gross_price)
    quote, expiry_notice = get_active_discount_quote(
        bot_id=bot_id,
        user=user,
        message_id=message_id,
        plan_id=selection.plan_id,
        quantity=qty,
    )
    extra_sections = [item for item in (flash_notice, expiry_notice) if item]

    if quote is not None:
        payable_text = (
            "رایگان (۰ تومان)"
            if quote.final_price == 0
            else f"{_number(quote.final_price)} {TOMAN_UNIT}"
        )
        if vip_quote.discount_amount > 0:
            discount_block = (
                f"👑 تخفیف خودکار حساب · {vip_quote.source_label} (−{_number(vip_quote.discount_amount)} {TOMAN_UNIT})\n"
                f"🏷️ کد تخفیف فعال · {quote.code} (−{_number(quote.discount_amount)} {TOMAN_UNIT})\n"
                f"💳 مبلغ قابل پرداخت · {payable_text}"
            )
        else:
            discount_block = (
                f"🏷️ کد تخفیف فعال · {quote.code} (−{_number(quote.discount_amount)} {TOMAN_UNIT})\n"
                f"💳 مبلغ قابل پرداخت · {payable_text}"
            )
        extra_sections.append(discount_block)
        clear_btn = InlineKeyboardButton(
            text=f"❌ حذف کد تخفیف ({quote.code})",
            callback_data=f"{CLEAR_PREFIX}{b62_encode(selection.plan_id)}",
        )
        rows = [[clear_btn], *menu.markup.inline_keyboard]
        return (
            replace(
                menu,
                text=_message(menu.text, *extra_sections),
                markup=InlineKeyboardMarkup(inline_keyboard=rows),
            ),
            quote,
        )

    if vip_quote.discount_amount > 0:
        payable_text = (
            "رایگان (۰ تومان)"
            if vip_quote.price_after_vip == 0
            else f"{_number(vip_quote.price_after_vip)} {TOMAN_UNIT}"
        )
        extra_sections.append(
            f"👑 تخفیف خودکار حساب · {vip_quote.source_label} (−{_number(vip_quote.discount_amount)} {TOMAN_UNIT})\n"
            f"💳 مبلغ قابل پرداخت · {payable_text}"
        )

    rows = list(menu.markup.inline_keyboard)
    can_enter_coupon = (
        selectors.has_usable_discount_codes()
        and vip_quote.price_after_vip > 0
        and (vip_quote.discount_amount == 0 or vip_quote.allow_stacking_with_coupon)
    )
    if can_enter_coupon:
        ask_btn = InlineKeyboardButton(
            text="🏷️ ثبت کد تخفیف",
            callback_data=f"{ASK_PREFIX}{b62_encode(selection.plan_id)}",
        )
        rows = [[ask_btn], *rows]
    updated_text = _message(menu.text, *extra_sections) if extra_sections else menu.text
    return replace(menu, text=updated_text, markup=InlineKeyboardMarkup(inline_keyboard=rows)), None


def handle_discount_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, str | None]:
    """Return (menu, summary_callback_to_redecorate_or_None)."""
    saved_back = cache.get(summary_back_key(bot_id, user.id, message_id))

    if data.startswith(ASK_PREFIX):
        plan_id = _parse_plan_id(data, ASK_PREFIX)
        if plan_id is None:
            return render_zibal_notice(STALE_NOTICE, HOME), None
        summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
        if plan is None or not (plan.is_on_demand_fulfillment or plan.available_count > 0):
            return render_zibal_notice("این پلن در حال حاضر موجود یا فعال نیست.", summary_cb), None
        cache.set(pending_input_key(bot_id, chat_id), (message_id, plan_id, summary_cb), COUPON_TTL)
        return coupon_prompt(summary_cb), None

    if data.startswith(CLEAR_PREFIX):
        plan_id = _parse_plan_id(data, CLEAR_PREFIX)
        if plan_id is None:
            return render_zibal_notice(STALE_NOTICE, HOME), None
        summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        clear_active_coupon(bot_id, user.id, message_id)
        clear_pending_input(bot_id, chat_id)
        return render_menu(summary_cb), summary_cb

    return render_zibal_notice(STALE_NOTICE, HOME), None


def apply_typed_coupon(
    raw_text: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    plan_id: int,
    summary_callback: str,
) -> tuple[CatalogMenu, str | None, str]:
    """Validate typed coupon text; return (menu, summary_cb_if_applied, flash_notice)."""
    candidate = " ".join((raw_text or "").split())
    if len(candidate) > 80:
        return coupon_prompt(summary_callback, error_message="طول کد تخفیف بیش از حد مجاز است."), None, ""
    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, target_message_id, plan_id)
    try:
        quote = preview_discount_for_plan(raw_code=candidate, customer=customer, plan_id=plan_id, quantity=qty)
    except ValidationError as exc:
        return coupon_prompt(summary_callback, error_message=" ".join(exc.messages)), None, ""

    clear_pending_input(bot_id, chat_id)
    cache.set(active_coupon_key(bot_id, user.id, target_message_id), (plan_id, quote.code), COUPON_TTL)
    base_menu = render_menu(summary_callback)
    return base_menu, summary_callback, f"✅ کد تخفیف {quote.code} اعمال شد."
