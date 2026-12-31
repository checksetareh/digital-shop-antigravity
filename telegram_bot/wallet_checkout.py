"""Two-step private Toman wallet checkout integrated into plan summaries."""

from dataclasses import replace
from decimal import Decimal
import re
from secrets import randbelow

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.signing import b62_decode, b62_encode

from catalog import selectors
from catalog.models import TOMAN_UNIT
from orders.discounts import DiscountQuote
from orders.phone_verification import PhoneVerificationRequired, assert_customer_phone_verified_for_payment
from orders.security_guards import assert_new_sales_allowed
from orders.services import get_or_update_customer
from orders.vip import AutomaticVipQuote, evaluate_automatic_vip_discount
from orders.wallet import InsufficientCredit, confirmed_toman_balance, purchase_with_wallet
from orders.wallet_topups import can_topup_wallet
from . import customer_input_checkout, discount_checkout, quantity_checkout, terms_checkout, wallet_topup
from .catalog import (
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    PURCHASES,
    _button,
    _message,
    _number,
    _text_length,
    render_zibal_notice,
)


PREFIX = "catalog:w:"
ASK_PREFIX = PREFIX + "ask:"
PAY_PREFIX = PREFIX + "pay:"
PRIVATE_NOTICE = "پرداخت با کیف‌پول فقط در گفت‌وگوی خصوصی خودتان با ربات مجاز است."
STALE_NOTICE = "این فرم پرداخت منقضی شده است. پلن مورد نظر را دوباره از ویترین باز کنید."
BACK_TTL = 3600
NONCE_TTL = 900
_NONCE_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ASK_PATTERN = re.compile(r"([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{1,11})")
_PAY_PATTERN = re.compile(r"([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{6})")
_MAX_TOMAN_PRICE = 10**12


def _back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-wallet:back:{bot_id}:{telegram_id}:{message_id}"


def _nonce_key(bot_id: int, telegram_id: int, nonce: str) -> str:
    return f"store-wallet:nonce:{bot_id}:{telegram_id}:{nonce}"


def _make_nonce() -> str:
    return "".join(_NONCE_ALPHABET[randbelow(len(_NONCE_ALPHABET))] for _ in range(6))


def _parse_ask(data: str) -> tuple[int, int] | None:
    if not data.startswith(ASK_PREFIX):
        return None
    match = _ASK_PATTERN.fullmatch(data[len(ASK_PREFIX):])
    if not match:
        return None
    plan_id = b62_decode(match[1])
    price = b62_decode(match[2])
    if 0 < plan_id <= MAX_OBJECT_ID and 0 <= price <= _MAX_TOMAN_PRICE:
        return plan_id, price
    return None


def _parse_pay(data: str) -> tuple[int, int, str] | None:
    if not data.startswith(PAY_PREFIX):
        return None
    match = _PAY_PATTERN.fullmatch(data[len(PAY_PREFIX):])
    if not match:
        return None
    plan_id = b62_decode(match[1])
    price = b62_decode(match[2])
    nonce = match[3]
    if 0 < plan_id <= MAX_OBJECT_ID and 0 <= price <= _MAX_TOMAN_PRICE:
        return plan_id, price, nonce
    return None


def attach_wallet_option(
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
    """Decorate an in-stock private plan summary with live wallet balance or free coupon/VIP CTA."""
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
    wallet_enabled = selectors.get_storefront_config().store_credit_enabled
    free_coupon = effective_price == 0 and discount_quote is not None
    free_vip = effective_price == 0 and discount_quote is None and resolved_vip.discount_amount > 0
    if not wallet_enabled and not free_coupon and not free_vip:
        return menu

    customer = get_or_update_customer(
        telegram_id=user.id, display_name=user.full_name, username=user.username,
    )
    cache.set(_back_key(bot_id, user.id, message_id), summary_callback, BACK_TTL)
    callback = f"{ASK_PREFIX}{b62_encode(selection.plan_id)}.{b62_encode(int(selection.price))}"

    if (free_coupon or free_vip) and not wallet_enabled:
        free_lbl = "🎁 دریافت رایگان با کد تخفیف" if free_coupon else "🎁 دریافت رایگان با تخفیف ۱۰۰٪ حساب کاربری"
        pay_row = [InlineKeyboardButton(text=free_lbl, callback_data=callback)]
        rows = [pay_row, *menu.markup.inline_keyboard]
        return replace(menu, markup=InlineKeyboardMarkup(inline_keyboard=rows))

    balance = confirmed_toman_balance(customer.pk)
    if balance >= effective_price:
        wallet_line = f"👛 اعتبار کیف‌پول شما · {_number(balance)} {TOMAN_UNIT}"
        if free_coupon:
            label = "🎁 دریافت رایگان با کد تخفیف"
        elif free_vip:
            label = "🎁 دریافت رایگان با تخفیف ۱۰۰٪ حساب کاربری"
        elif effective_price > 0:
            label = f"👛 پرداخت با کیف‌پول ({_number(effective_price)} {TOMAN_UNIT})"
        else:
            label = "👛 دریافت آنی با کیف‌پول (رایگان)"
        pay_row = [InlineKeyboardButton(text=label, callback_data=callback)]
        rows = [pay_row, *menu.markup.inline_keyboard]
        return replace(
            menu,
            text=_message(menu.text, wallet_line),
            markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    shortage = effective_price - balance
    wallet_line = (
        f"👛 اعتبار کیف‌پول شما · {_number(balance)} {TOMAN_UNIT} "
        f"(کمبود اعتبار: {_number(shortage)} {TOMAN_UNIT})"
    )
    if can_topup_wallet():
        wallet_topup.set_return_target(bot_id, user.id, message_id, summary_callback)
        topup_btn = InlineKeyboardButton(
            text=f"➕ شارژ کیف‌پول (تکمیل کسری {_number(shortage)} {TOMAN_UNIT})",
            callback_data=f"{wallet_topup.FROM_SUMMARY_PREFIX}{b62_encode(int(shortage))}",
        )
        rows = [[topup_btn], *menu.markup.inline_keyboard]
        return replace(
            menu,
            text=_message(menu.text, wallet_line),
            markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    return replace(menu, text=_message(menu.text, wallet_line))


def handle_wallet_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    button_present: bool,
) -> CatalogMenu:
    saved_back = cache.get(_back_key(bot_id, user.id, message_id))

    if data.startswith(ASK_PREFIX):
        parsed = _parse_ask(data)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_price = parsed
        cancel_target = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"

        plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
        if plan is None:
            return render_zibal_notice("این پلن یا محصول آن اکنون در دسترس نیست.", HOME)
        qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan.pk)
        if not plan.is_on_demand_fulfillment:
            if plan.available_count <= 0:
                return render_zibal_notice("موجودی این پلن به پایان رسیده است.", cancel_target)
            if plan.available_count < qty:
                return render_zibal_notice(
                    f"موجودی آزاد فعلی این پلن ({_number(plan.available_count)} عدد) کمتر از تعداد انتخابی ({_number(qty)} عدد) است.",
                    cancel_target,
                )
        if plan.price != quoted_price:
            return render_zibal_notice("قیمت این پلن تغییر کرده است. خلاصهٔ پلن را دوباره باز کنید.", cancel_target)

        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan.pk)
        if plan.requires_customer_input and not saved_cust_input:
            return render_zibal_notice("ابتدا مشخصات اکانت خود را در خلاصهٔ پلن ثبت کنید.", cancel_target)
        if plan.product.requires_pre_purchase_terms and not terms_checkout.has_accepted_product_terms(
            bot_id,
            user.id,
            product_id=plan.product_id,
            terms_text=plan.product.effective_account_terms,
        ):
            return render_zibal_notice(
                "پیش از خرید این محصول، ابتدا قوانین استفاده از اکانت را در خلاصهٔ پلن مطالعه و تأیید کنید.",
                cancel_target,
            )

        storefront_cfg = selectors.get_storefront_config()
        try:
            assert_new_sales_allowed(storefront_cfg=storefront_cfg)
        except ValidationError as exc:
            return render_zibal_notice(" ".join(exc.messages), cancel_target)

        gross_price = plan.price * qty
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        vip_quote = evaluate_automatic_vip_discount(customer=customer, base_price=gross_price)

        quote, expiry_notice = discount_checkout.get_active_discount_quote(
            bot_id=bot_id, user=user, message_id=message_id, plan_id=plan_id, quantity=qty,
        )
        if expiry_notice:
            return render_zibal_notice(expiry_notice, cancel_target)

        effective_price = quote.final_price if quote is not None else vip_quote.price_after_vip
        applied_code = quote.code if quote is not None else None
        wallet_enabled = selectors.get_storefront_config().store_credit_enabled
        if effective_price > 0 and not wallet_enabled:
            return render_zibal_notice("پرداخت با اعتبار کیف‌پول در حال حاضر فعال نیست.", cancel_target)
        if effective_price > 0:
            try:
                assert_customer_phone_verified_for_payment(
                    customer=customer,
                    channel_kind="wallet",
                    amount_toman=effective_price,
                )
            except PhoneVerificationRequired as exc:
                from . import phone_verification_bot

                return phone_verification_bot.build_phone_verification_prompt_envelope(
                    bot_id=bot_id,
                    chat_id=user.id,
                    target_message_id=message_id,
                    resume_callback=cancel_target,
                    reason_text=" ".join(exc.messages),
                )

        balance = confirmed_toman_balance(customer.pk)
        if effective_price > 0 and balance < effective_price:
            shortage = effective_price - balance
            return render_zibal_notice(
                f"اعتبار کیف‌پول کافی نیست.\n"
                f"اعتبار فعلی · {_number(balance)} {TOMAN_UNIT}\n"
                f"کمبود اعتبار · {_number(shortage)} {TOMAN_UNIT}",
                cancel_target,
            )

        nonce = _make_nonce()
        cache.set(_nonce_key(bot_id, user.id, nonce), (plan.pk, int(plan.price), applied_code, qty), NONCE_TTL)
        pay_cb = f"{PAY_PREFIX}{b62_encode(plan.pk)}.{b62_encode(int(plan.price))}.{nonce}"
        remaining = balance - effective_price
        if effective_price == 0 and quote:
            title = "🎁 تأیید دریافت رایگان با کد تخفیف"
        elif effective_price == 0 and vip_quote.discount_amount > 0:
            title = "🎁 تأیید دریافت رایگان با تخفیف ۱۰۰٪ حساب کاربری"
        else:
            title = "👛 تأیید خرید با کیف‌پول"
        detail_lines = [
            f"محصول · {' '.join(plan.product.name.split())}",
            f"پلن · {' '.join(plan.name.split())} ({_number(plan.duration_days)} روز)",
        ]
        if qty > 1:
            detail_lines.append(
                f"تعداد · {_number(qty)} عدد (قیمت واحد: {_number(plan.price)} {TOMAN_UNIT} · تحویل فایل txt)"
            )
        if saved_cust_input:
            detail_lines.append(f"مشخصات اکانت شما · {saved_cust_input}")
        if vip_quote.discount_amount > 0 and quote is not None:
            detail_lines.extend([
                f"قیمت پایه · {_number(gross_price)} {TOMAN_UNIT}",
                f"تخفیف خودکار حساب · {vip_quote.source_label} (−{_number(vip_quote.discount_amount)} {TOMAN_UNIT})",
                f"کد تخفیف · {quote.code} (−{_number(quote.discount_amount)} {TOMAN_UNIT})",
                f"مبلغ قابل پرداخت · {_number(effective_price)} {TOMAN_UNIT}",
            ])
        elif vip_quote.discount_amount > 0:
            detail_lines.extend([
                f"قیمت پایه · {_number(gross_price)} {TOMAN_UNIT}",
                f"تخفیف خودکار حساب · {vip_quote.source_label} (−{_number(vip_quote.discount_amount)} {TOMAN_UNIT})",
                f"مبلغ قابل پرداخت · {_number(effective_price)} {TOMAN_UNIT}",
            ])
        elif quote is not None:
            detail_lines.extend([
                f"قیمت پایه · {_number(gross_price)} {TOMAN_UNIT}",
                f"کد تخفیف · {quote.code} (−{_number(quote.discount_amount)} {TOMAN_UNIT})",
                f"مبلغ قابل پرداخت · {_number(effective_price)} {TOMAN_UNIT}",
            ])
        else:
            detail_lines.append(f"مبلغ قابل کسر · {_number(effective_price)} {TOMAN_UNIT}")
        if wallet_enabled or effective_price > 0:
            detail_lines.extend([
                f"اعتبار فعلی · {_number(balance)} {TOMAN_UNIT}",
                f"اعتبار پس از خرید · {_number(remaining)} {TOMAN_UNIT}",
            ])
        prompt = (
            "با تأیید نهایی، سفارش رایگان با کد تخفیف بلافاصله ثبت و ارسال می‌شود."
            if effective_price == 0
            else "با تأیید نهایی، مبلغ از کیف‌پول شما کسر و سفارش بلافاصله ثبت می‌شود."
        )
        text = _message(title, "\n".join(detail_lines), prompt)
        confirm_label = (
            f"✅ تأیید و پرداخت {_number(effective_price)} {TOMAN_UNIT}"
            if effective_price > 0
            else "✅ تأیید و دریافت رایگان"
        )
        rows = [
            [InlineKeyboardButton(text=confirm_label, callback_data=pay_cb)],
            [_button("↩️ انصراف و بازگشت", cancel_target), _button(HOME_LABEL, HOME)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    if data.startswith(PAY_PREFIX):
        parsed_pay = _parse_pay(data)
        if parsed_pay is None or not button_present:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_price, nonce = parsed_pay
        cancel_target = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        nonce_state = cache.get(_nonce_key(bot_id, user.id, nonce))
        if nonce_state is not None:
            if nonce_state[:2] != (plan_id, quoted_price):
                return render_zibal_notice(STALE_NOTICE, HOME)
            applied_code = nonce_state[2]
            qty = int(nonce_state[3]) if len(nonce_state) >= 4 else 1
        else:
            # Never drop an active coupon or bulk quantity silently if the confirmation nonce expired.
            if (
                cache.get(discount_checkout.active_coupon_key(bot_id, user.id, message_id)) is not None
                or quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan_id) > 1
            ):
                return render_zibal_notice(STALE_NOTICE, cancel_target)
            applied_code = None
            qty = 1

        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan_id)
        terms_ok = terms_checkout.has_accepted_terms_for_plan(bot_id, user.id, plan_id)
        attempt_key = f"wallet:{bot_id}:{user.id}:{plan_id}:{nonce}"
        try:
            result = purchase_with_wallet(
                customer=customer,
                plan_id=plan_id,
                quoted_price=quoted_price,
                attempt_key=attempt_key,
                quantity=qty,
                discount_code=applied_code,
                customer_input=saved_cust_input,
                terms_accepted=terms_ok,
            )
        except InsufficientCredit as exc:
            shortage = max(Decimal(0), exc.required - exc.balance)
            return render_zibal_notice(
                f"اعتبار کیف‌پول کافی نیست.\n"
                f"اعتبار فعلی · {_number(exc.balance)} {TOMAN_UNIT}\n"
                f"کمبود اعتبار · {_number(shortage)} {TOMAN_UNIT}",
                cancel_target,
            )
        except PhoneVerificationRequired as exc:
            from . import phone_verification_bot

            return phone_verification_bot.build_phone_verification_prompt_envelope(
                bot_id=bot_id,
                chat_id=user.id,
                target_message_id=message_id,
                resume_callback=cancel_target,
                reason_text=" ".join(exc.messages),
            )
        except ValidationError as exc:
            return render_zibal_notice(" ".join(exc.messages), cancel_target)

        discount_checkout.clear_active_coupon(bot_id, user.id, message_id)
        quantity_checkout.clear_selected_quantity(bot_id, user.id, message_id)
        customer_input_checkout.clear_saved_customer_input(bot_id, user.id, plan_id)
        terms_checkout.clear_accepted_terms_for_plan(bot_id, user.id, plan_id)
        order = result.order
        if order.amount == 0 and order.vip_discount_amount > 0 and not order.discount_code_text:
            title = "✅ سفارش رایگان با تخفیف ویژه ثبت شد"
        elif order.amount == 0 and order.discount_amount:
            title = "✅ سفارش رایگان با کد تخفیف ثبت شد"
        else:
            title = "✅ خرید با کیف‌پول انجام شد"
        receipt_parts = [
            f"شمارهٔ سفارش · {order.number}",
            f"محصول · {' '.join(order.product_name.split())}",
            f"پلن · {' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز)",
        ]
        if order.quantity > 1:
            receipt_parts.append(f"تعداد · {_number(order.quantity)} عدد")
        if order.customer_input:
            receipt_parts.append(f"مشخصات اکانت شما · {order.customer_input}")
        if order.discount_amount:
            receipt_parts.append(
                f"تخفیف اعمال‌شده · {_number(order.discount_amount)} {order.unit}"
                + (f" ({order.discount_code_text})" if order.discount_code_text else "")
            )
        receipt_parts.append(f"مبلغ پرداخت‌شده · {_number(order.amount)} {order.unit}")
        if selectors.get_storefront_config().store_credit_enabled or order.amount > 0:
            receipt_parts.append(f"اعتبار باقی‌مانده · {_number(result.remaining_balance)} {TOMAN_UNIT}")
        delivery_note = (
            "👨‍💻 سفارش شما ثبت شد و توسط اپراتور انجام و نتیجه در همین گفت‌وگو برایتان ارسال خواهد شد."
            if order.is_manual_fulfillment
            else (
                "📄 سفارش تعدادی شما در صف تحویل قرار گرفت و تمام اقلام یک‌جا در قالب فایل txt در همین گفت‌وگو ارسال می‌شوند."
                if order.quantity > 1
                else "📦 سفارش شما در صف تحویل قرار گرفت و محتوای آن در همین گفت‌وگو ارسال می‌شود."
            )
        )
        text = _message(title, "\n".join(receipt_parts), delivery_note)
        rows = [
            [_button("🧾 جزئیات این خرید", f"{PURCHASES}:detail:{order.pk}:1")],
            [_button("🏠 بازگشت به ویترین", HOME)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    return render_zibal_notice(STALE_NOTICE, HOME)
