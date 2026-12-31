"""Telegram Bot Card-to-Card (کارت‌به‌کارت) checkout, receipt photo/code upload, card management, and 1-click operator review."""

import re

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.signing import b62_decode, b62_encode
from django.db import connections

from catalog.models import TOMAN_UNIT
from config.operations import logger
from orders.card_to_card import (
    ROTATION_LABELS,
    approve_card_to_card_submission,
    archive_destination_bank_card,
    authorized_c2c_operator_chat_ids,
    cancel_awaiting_c2c_submission,
    card_remaining_daily_capacity,
    cards_with_today_usage,
    create_destination_bank_card,
    cycle_card_to_card_rotation_mode,
    pending_c2c_submissions_queryset,
    reject_card_to_card_submission,
    restore_destination_bank_card,
    set_card_to_card_instructions,
    start_order_card_to_card_checkout,
    start_topup_card_to_card_checkout,
    submit_card_to_card_receipt,
    toggle_destination_bank_card,
    update_destination_card_daily_limit,
)
from orders.bot_permissions import (
    ROLE_PERMISSION_DENIED_NOTICE,
    SCOPE_C2C_MANAGE_CARDS,
    SCOPE_C2C_REVIEW,
    has_bot_permission,
)
from orders.gateways import get_gateway_runtime_config, toggle_gateway_flag
from orders.models import CardToCardSubmission, DestinationBankCard, Order
from orders.security_guards import ActiveReservationsCapReached
from orders.services import get_or_update_customer
from orders.wallet import WalletDisabled
from . import customer_input_checkout, discount_checkout, quantity_checkout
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


# Buyer callback prefixes
C2C_PREFIX = "catalog:c2c:"
C2C_ASK_PREFIX = C2C_PREFIX + "ask:"
C2C_CANCEL_PREFIX = C2C_PREFIX + "can:"
C2C_CHECK_PREFIX = C2C_PREFIX + "chk:"

# Order & Wallet Top-Up starter prefixes
ORDER_C2C_PREFIX = "catalog:g:c2c:"
TOPUP_C2C_PREFIX = "catalog:wt:payc:"

# Operator / Admin callback prefixes
ADMIN_C2C_PREFIX = "catalog:adm:c2c:"
OPEN_C2C_HUB = ADMIN_C2C_PREFIX + "hub"
TOGGLE_C2C = ADMIN_C2C_PREFIX + "tog"
CYCLE_ROTATION = ADMIN_C2C_PREFIX + "rot"
ASK_INSTRUCTIONS = ADMIN_C2C_PREFIX + "ins"
CARDS_LIST = ADMIN_C2C_PREFIX + "cards"
CARD_ADD_ASK = ADMIN_C2C_PREFIX + "cadd"
CARD_VIEW_PREFIX = ADMIN_C2C_PREFIX + "cv:"
CARD_TOGGLE_PREFIX = ADMIN_C2C_PREFIX + "ctog:"
CARD_LIMIT_ASK_PREFIX = ADMIN_C2C_PREFIX + "clim:"
CARD_ARCHIVE_PREFIX = ADMIN_C2C_PREFIX + "carc:"
CARD_RESTORE_PREFIX = ADMIN_C2C_PREFIX + "cres:"
QUEUE_LIST_PREFIX = ADMIN_C2C_PREFIX + "q:"
SUB_VIEW_PREFIX = ADMIN_C2C_PREFIX + "sv:"
SUB_PHOTO_PREFIX = ADMIN_C2C_PREFIX + "sp:"
APPROVE_PREFIX = ADMIN_C2C_PREFIX + "ok:"
REJECT_ASK_PREFIX = ADMIN_C2C_PREFIX + "rj:"

PRIVATE_NOTICE = "پرداخت کارت‌به‌کارت فقط در گفت‌وگوی خصوصی خودتان با ربات امکان‌پذیر است."
STALE_NOTICE = "این فرم پرداخت منقضی شده است. لطفاً دوباره از ویترین یا کیف‌پول اقدام کنید."
STATE_TTL = 3600
_PLAN_PRICE_RE = re.compile(r"([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{1,11})")
_B62_RE = re.compile(r"[0-9A-Za-z]{1,11}")
_MAX_TOMAN = 10**12


def pending_buyer_receipt_key(bot_id: int, chat_id: int) -> str:
    return f"store-c2c:buyer-receipt:{bot_id}:{chat_id}"


def clear_pending_buyer_receipt(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_buyer_receipt_key(bot_id, chat_id))


def pending_admin_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-c2c:admin-input:{bot_id}:{chat_id}"


def clear_pending_admin_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_input_key(bot_id, chat_id))


def _decode_b62(raw: str, *, max_val: int = MAX_OBJECT_ID) -> int | None:
    if not _B62_RE.fullmatch(raw or ""):
        return None
    val = b62_decode(raw)
    return val if 0 < val <= max_val else None


def _parse_plan_and_price(data: str, prefix: str) -> tuple[int, int] | None:
    if not data.startswith(prefix):
        return None
    match = _PLAN_PRICE_RE.fullmatch(data[len(prefix) :])
    if not match:
        return None
    plan_id = b62_decode(match[1])
    price = b62_decode(match[2])
    if 0 < plan_id <= MAX_OBJECT_ID and 0 <= price <= _MAX_TOMAN:
        return plan_id, price
    return None


def render_buyer_c2c_invoice(
    submission: CardToCardSubmission,
    *,
    back_callback: str,
    error_notice: str = "",
) -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    is_order = submission.target_kind == CardToCardSubmission.TargetKind.ORDER
    title = "💳 پرداخت کارت‌به‌کارت سفارش" if is_order else "💳 شارژ کیف‌پول با کارت‌به‌کارت"

    details = [f"شمارهٔ پیگیری · {submission.number}"]
    if is_order and submission.order is not None:
        order = submission.order
        details.extend([
            f"شمارهٔ سفارش · {order.number}",
            f"محصول · {' '.join(order.product_name.split())}",
            f"پلن · {' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز)",
        ])
        if order.quantity > 1:
            details.append(f"تعداد · {_number(order.quantity)} عدد (تحویل یک‌جا در فایل txt)")
        if order.customer_input:
            details.append(f"مشخصات اکانت · {order.customer_input}")
        if order.discount_amount > 0:
            details.append(f"تخفیف اعمال‌شده · −{_number(order.discount_amount)} {order.unit}")
    elif submission.wallet_topup is not None:
        details.append(f"شمارهٔ تراکنش شارژ · {submission.wallet_topup.number}")

    raw_card = submission.card_number_snapshot
    details.extend([
        "",
        f"💰 مبلغ دقیق قابل واریز · {_number(submission.amount_toman)} {TOMAN_UNIT}",
        f"🏦 بانک مقصد · {submission.bank_name_snapshot}",
        f"💳 شماره کارت (لمس برای کپی) · {raw_card}",
        f"💳 خوانا · {submission.spaced_card_snapshot}",
        f"👤 به نام · {submission.holder_name_snapshot}",
    ])
    if submission.sheba_number_snapshot:
        details.append(f"🏛️ شماره شبا · {submission.sheba_number_snapshot}")
    if cfg.card_to_card_instructions:
        details.append(f"\n📌 توجه · {cfg.card_to_card_instructions}")

    prompt = (
        "📤 پس از انتقال وجه، همین الان «عکس رسید واریز» یا «کد پیگیری بانکی» "
        "را مستقیماً در همین گفت‌وگو ارسال کنید تا اپراتور تأیید کند."
    )
    guide = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt

    sub_b62 = b62_encode(submission.pk)
    rows = [
        [_button("❌ انصراف و آزادسازی رزرو", f"{C2C_CANCEL_PREFIX}{sub_b62}")],
        [_button("↩️ بازگشت", back_callback), _button(HOME_LABEL, HOME)],
    ]

    full_text = _message(title, "\n".join(details), guide)
    entities = [MessageEntity(type="bold", offset=0, length=_text_length(title))]
    card_marker = f"لمس برای کپی) · {raw_card}"
    marker_idx = full_text.find(card_marker)
    if marker_idx != -1:
        card_start_str = full_text[: marker_idx + len("لمس برای کپی) · ")]
        entities.append(
            MessageEntity(
                type="code",
                offset=_text_length(card_start_str),
                length=_text_length(raw_card),
            )
        )
    return CatalogMenu(full_text, InlineKeyboardMarkup(inline_keyboard=rows), entities)


def render_buyer_c2c_submitted_menu(submission: CardToCardSubmission) -> CatalogMenu:
    title = "⏳ رسید پرداخت شما دریافت شد و در صف تأیید است"
    is_order = submission.target_kind == CardToCardSubmission.TargetKind.ORDER
    target_line = (
        f"شمارهٔ سفارش · {submission.order.number}\n"
        f"محصول · {' '.join(submission.order.product_name.split())} — {' '.join(submission.order.plan_name.split())}"
        if (is_order and submission.order is not None)
        else f"نوع تراکنش · شارژ کیف‌پول ({submission.wallet_topup.number if submission.wallet_topup else '—'})"
    )
    receipt_kind = (
        "🖼️ تصویر رسید بانکی"
        + (f" + کد/توضیح ({_shorten(submission.tracking_code, 36)})" if submission.tracking_code else "")
        if submission.receipt_photo_file_id
        else f"🔢 کد پیگیری: {_shorten(submission.tracking_code, 48)}"
    )
    body = (
        f"شمارهٔ پیگیری · {submission.number}\n"
        f"{target_line}\n"
        f"مبلغ · {_number(submission.amount_toman)} {TOMAN_UNIT}\n"
        f"کارت مقصد · {submission.bank_name_snapshot} ({submission.formatted_card_snapshot})\n"
        f"مدرک ثبت‌شده · {receipt_kind}"
    )
    guide = (
        "رسید شما برای اپراتور ارسال شد. به محض تأیید، نتیجه و محتوای سفارش/شارژ "
        "به‌صورت خودکار در همین گفت‌وگو برایتان ارسال می‌شود."
    )
    sub_b62 = b62_encode(submission.pk)
    rows = [
        [_button("🔄 بررسی وضعیت تأیید", f"{C2C_CHECK_PREFIX}{sub_b62}")],
        [_button("👤 حساب من", ACCOUNT), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def prepare_order_c2c_checkout_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
    back_callback: str,
) -> CatalogMenu:
    try:
        parsed = _parse_plan_and_price(data, ORDER_C2C_PREFIX)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME)
        plan_id, quoted_price = parsed
        qty = quantity_checkout.peek_selected_quantity(bot_id, user.id, message_id, plan_id)

        quote, expiry_notice = discount_checkout.get_active_discount_quote(
            bot_id=bot_id, user=user, message_id=message_id, plan_id=plan_id, quantity=qty,
        )
        if expiry_notice:
            return render_zibal_notice(expiry_notice, back_callback)

        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        applied_code = quote.code if quote is not None else None
        saved_cust_input = customer_input_checkout.get_saved_customer_input(bot_id, user.id, plan_id)
        from . import terms_checkout

        terms_ok = terms_checkout.has_accepted_terms_for_plan(bot_id, user.id, plan_id)
        submission = start_order_card_to_card_checkout(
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

        cache.set(
            pending_buyer_receipt_key(bot_id, chat_id),
            (message_id, submission.pk, back_callback),
            STATE_TTL,
        )
        return render_buyer_c2c_invoice(submission, back_callback=back_callback)
    except ActiveReservationsCapReached as exc:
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
    except ValidationError as exc:
        from orders.phone_verification import PhoneVerificationRequired

        if isinstance(exc, PhoneVerificationRequired):
            from . import phone_verification_bot

            fallback_resume = back_callback or (f"catalog:plan:{plan_id}" if "plan_id" in locals() else HOME)
            return phone_verification_bot.build_phone_verification_prompt_envelope(
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=message_id,
                resume_callback=fallback_resume,
                reason_text=" ".join(exc.messages),
            )
        return render_zibal_notice(" ".join(exc.messages), back_callback or HOME)
    finally:
        connections.close_all()


def prepare_topup_c2c_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
    back_callback: str,
) -> CatalogMenu:
    try:
        if not data.startswith(TOPUP_C2C_PREFIX):
            return render_zibal_notice(STALE_NOTICE, ACCOUNT)
        amount = _decode_b62(data[len(TOPUP_C2C_PREFIX) :], max_val=_MAX_TOMAN)
        if amount is None:
            return render_zibal_notice(STALE_NOTICE, ACCOUNT)
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        submission = start_topup_card_to_card_checkout(customer=customer, amount=amount)
        cache.set(
            pending_buyer_receipt_key(bot_id, chat_id),
            (message_id, submission.pk, back_callback),
            STATE_TTL,
        )
        return render_buyer_c2c_invoice(submission, back_callback=back_callback)
    except WalletDisabled:
        return render_zibal_notice("کیف‌پول فروشگاه در حال حاضر غیرفعال است.", ACCOUNT)
    except ValidationError as exc:
        from orders.phone_verification import PhoneVerificationRequired

        if isinstance(exc, PhoneVerificationRequired):
            from . import phone_verification_bot

            resume_cb = (
                f"catalog:wt:amt:{b62_encode(int(amount))}"
                if ("amount" in locals() and amount is not None)
                else (back_callback or ACCOUNT)
            )
            return phone_verification_bot.build_phone_verification_prompt_envelope(
                bot_id=bot_id,
                chat_id=chat_id,
                target_message_id=message_id,
                resume_callback=resume_cb,
                reason_text=" ".join(exc.messages),
            )
        return render_zibal_notice(" ".join(exc.messages), back_callback or ACCOUNT)
    finally:
        connections.close_all()


def handle_buyer_c2c_callback_sync(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    try:
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        if data.startswith(C2C_ASK_PREFIX):
            sub_id = _decode_b62(data[len(C2C_ASK_PREFIX) :])
            if sub_id is None:
                return render_zibal_notice(STALE_NOTICE, HOME)
            sub = (
                CardToCardSubmission.objects.select_related("order", "wallet_topup", "destination_card")
                .filter(pk=sub_id, customer=customer)
                .first()
            )
            if sub is None or sub.status != CardToCardSubmission.Status.AWAITING_RECEIPT:
                return render_zibal_notice("این درخواست کارت‌به‌کارت دیگر در وضعیت ارسال رسید نیست.", HOME)
            back_cb = f"catalog:plan:{sub.order.plan_id}" if (sub.order and sub.order.plan_id) else ACCOUNT
            cache.set(pending_buyer_receipt_key(bot_id, chat_id), (message_id, sub.pk, back_cb), STATE_TTL)
            return render_buyer_c2c_invoice(sub, back_callback=back_cb)

        if data.startswith(C2C_CANCEL_PREFIX):
            sub_id = _decode_b62(data[len(C2C_CANCEL_PREFIX) :])
            if sub_id is None:
                return render_zibal_notice(STALE_NOTICE, HOME)
            clear_pending_buyer_receipt(bot_id, chat_id)
            sub = cancel_awaiting_c2c_submission(customer=customer, submission_id=sub_id)
            back_cb = f"catalog:plan:{sub.order.plan_id}" if (sub.order and sub.order.plan_id) else ACCOUNT
            return render_zibal_notice(
                f"درخواست کارت‌به‌کارت ({sub.number}) لغو شد و رزرو موجودی آزاد گردید.",
                back_cb,
            )

        if data.startswith(C2C_CHECK_PREFIX):
            sub_id = _decode_b62(data[len(C2C_CHECK_PREFIX) :])
            if sub_id is None:
                return render_zibal_notice(STALE_NOTICE, HOME)
            sub = (
                CardToCardSubmission.objects.select_related("order", "wallet_topup")
                .filter(pk=sub_id, customer=customer)
                .first()
            )
            if sub is None:
                return render_zibal_notice(STALE_NOTICE, HOME)
            if sub.status == CardToCardSubmission.Status.APPROVED:
                title = "✅ پرداخت کارت‌به‌کارت شما تأیید شده است"
                rows = [[_button("👤 حساب من", ACCOUNT), _button(HOME_LABEL, HOME)]]
                if sub.target_kind == CardToCardSubmission.TargetKind.ORDER and sub.order_id:
                    rows.insert(0, [_button("🧾 مشاهده جزئیات خرید", f"{PURCHASES}:detail:{sub.order_id}:1")])
                bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
                body = f"شمارهٔ پیگیری · {sub.number}\nمبلغ تأییدشده · {_number(sub.amount_toman)} {TOMAN_UNIT}"
                return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])
            if sub.status == CardToCardSubmission.Status.REJECTED:
                reason = sub.rejection_reason or "توسط اپراتور تأیید نشد."
                return render_zibal_notice(
                    f"❌ رسید کارت‌به‌کارت ({sub.number}) تأیید نشد.\nعلت · {reason}",
                    HOME,
                )
            if sub.status == CardToCardSubmission.Status.PENDING_REVIEW:
                return render_buyer_c2c_submitted_menu(sub)
            return render_zibal_notice(f"وضعیت درخواست {sub.number} · {sub.get_status_display()}", HOME)

        return render_zibal_notice(STALE_NOTICE, HOME)
    except ValidationError as exc:
        return render_zibal_notice(" ".join(exc.messages), HOME)
    finally:
        connections.close_all()


def apply_buyer_c2c_receipt_sync(
    *,
    pending_state: tuple,
    user: User,
    bot_id: int,
    chat_id: int,
    tracking_code: str = "",
    photo_file_id: str = "",
    customer_note: str = "",
) -> tuple[CatalogMenu, CardToCardSubmission | None]:
    """Save buyer's photo/tracking receipt; return (menu_to_show, submitted_obj_for_operator_push)."""
    target_msg_id, submission_id, back_cb = pending_state
    try:
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        try:
            submitted = submit_card_to_card_receipt(
                customer=customer,
                submission_id=submission_id,
                tracking_code=tracking_code,
                photo_file_id=photo_file_id,
                customer_note=customer_note,
            )
        except ValidationError as exc:
            err_msg = " ".join(exc.messages)
            sub = (
                CardToCardSubmission.objects.select_related("order", "wallet_topup", "destination_card")
                .filter(pk=submission_id, customer=customer)
                .first()
            )
            if sub is not None and sub.status == CardToCardSubmission.Status.AWAITING_RECEIPT:
                cache.set(pending_buyer_receipt_key(bot_id, chat_id), pending_state, STATE_TTL)
                return render_buyer_c2c_invoice(sub, back_callback=back_cb, error_notice=err_msg), None
            clear_pending_buyer_receipt(bot_id, chat_id)
            return render_zibal_notice(err_msg, back_cb or HOME), None

        clear_pending_buyer_receipt(bot_id, chat_id)
        return render_buyer_c2c_submitted_menu(submitted), submitted
    finally:
        connections.close_all()


# ==============================================================================
# Operator Real-Time Push Notification & In-Bot Admin Management (/cards, /c2c)
# ==============================================================================

def format_operator_submission_summary(sub: CardToCardSubmission, *, header: str | None = None) -> str:
    if header is None:
        if sub.status == CardToCardSubmission.Status.PENDING_REVIEW:
            header = "💳 رسید جدید پرداخت کارت‌به‌کارت (منتظر تأیید اپراتور)"
        elif sub.status == CardToCardSubmission.Status.APPROVED:
            header = "✅ رسید پرداخت کارت‌به‌کارت (تأیید و تکمیل شد)"
        elif sub.status == CardToCardSubmission.Status.REJECTED:
            header = "❌ رسید پرداخت کارت‌به‌کارت (رد شد)"
        else:
            header = f"💳 رسید کارت‌به‌کارت ({sub.get_status_display()})"

    buyer = sub.customer
    uname = f" (@{buyer.username})" if buyer.username else ""
    lines = [
        header,
        f"شمارهٔ پیگیری · {sub.number}",
        f"مشتری · {' '.join(buyer.display_name.split())}{uname} [{buyer.telegram_id}]",
    ]
    if sub.target_kind == CardToCardSubmission.TargetKind.ORDER and sub.order is not None:
        ord_obj = sub.order
        qty_s = f" × {_number(ord_obj.quantity)} عدد" if ord_obj.quantity > 1 else ""
        lines.append(
            f"بابت · خرید سفارش {ord_obj.number}\n"
            f"محصول · {' '.join(ord_obj.product_name.split())} — {' '.join(ord_obj.plan_name.split())}{qty_s}"
        )
    elif sub.wallet_topup is not None:
        lines.append(f"بابت · شارژ کیف‌پول ({sub.wallet_topup.number})")

    lines.extend([
        f"💰 مبلغ فاکتور · {_number(sub.amount_toman)} {TOMAN_UNIT}",
        f"🏦 کارت مقصد · {sub.bank_name_snapshot} ({sub.formatted_card_snapshot} · {sub.holder_name_snapshot})",
    ])
    if sub.tracking_code:
        lines.append(f"🔢 کد/مشخصات ارسالی · {sub.tracking_code}")
    if sub.customer_note and sub.customer_note != sub.tracking_code:
        lines.append(f"📝 کپشن مشتری · {_shorten(sub.customer_note, 180)}")
    if sub.receipt_photo_file_id:
        lines.append("🖼️ تصویر رسید · پیوست شده")
    if sub.status == CardToCardSubmission.Status.REJECTED and sub.rejection_reason:
        lines.append(f"❗ علت رد · {sub.rejection_reason}")
    return "\n".join(lines)


def build_operator_review_markup(sub: CardToCardSubmission, *, include_back_to_queue: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if sub.status == CardToCardSubmission.Status.PENDING_REVIEW:
        rows.append([
            InlineKeyboardButton(
                text=f"✅ تأیید آنی پرداخت ({_number(sub.amount_toman)} {TOMAN_UNIT})",
                callback_data=f"{APPROVE_PREFIX}{sub.pk}",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                text="❌ رد با ذکر علت",
                callback_data=f"{REJECT_ASK_PREFIX}{sub.pk}",
            )
        ])
        if include_back_to_queue and sub.receipt_photo_file_id:
            rows.append([
                InlineKeyboardButton(
                    text="🖼️ نمایش تصویر رسید ارسالی",
                    callback_data=f"{SUB_PHOTO_PREFIX}{sub.pk}",
                )
            ])
    if include_back_to_queue:
        rows.append([
            InlineKeyboardButton(text="📋 صف رسیدهای منتظر تأیید", callback_data=f"{QUEUE_LIST_PREFIX}1"),
            InlineKeyboardButton(text="💳 مدیریت کارت‌ها", callback_data=OPEN_C2C_HUB),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_operators_of_c2c_submission(bot, submission: CardToCardSubmission) -> int:
    """Push the buyer's receipt photo (or tracking text) with 1-click ✅ Approve / ❌ Reject buttons to bot admins."""
    admin_ids = await _load_operator_ids_async()
    if not admin_ids:
        return 0

    text = format_operator_submission_summary(submission)
    markup = build_operator_review_markup(submission, include_back_to_queue=False)
    sent_count = 0

    for chat_id in admin_ids:
        try:
            if submission.receipt_photo_file_id and len(text) <= 1024:
                try:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=submission.receipt_photo_file_id,
                        caption=text,
                        reply_markup=markup,
                        parse_mode=None,
                    )
                    sent_count += 1
                    continue
                except TelegramBadRequest:
                    pass
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=markup,
                parse_mode=None,
            )
            sent_count += 1
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError):
            logger.warning("event=c2c.operator_notify_failed chat_id=%s", chat_id)
    return sent_count


async def _load_operator_ids_async() -> list[int]:
    import asyncio

    def _query():
        try:
            return authorized_c2c_operator_chat_ids()
        finally:
            connections.close_all()

    return await asyncio.to_thread(_query)


def render_admin_c2c_hub(*, notice: str = "", can_manage_cards: bool = True) -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    all_cards = list(cards_with_today_usage(DestinationBankCard.objects.filter(archived_at__isnull=True)).order_by("sort_order", "pk"))
    active_cards = [c for c in all_cards if c.is_active]
    pending_cnt = pending_c2c_submissions_queryset().count()

    state = "🟢 فعال" if (cfg.card_to_card_enabled and active_cards) else (
        "🟡 فعال (بدون کارت مقصد فعال!)" if cfg.card_to_card_enabled else "🔴 غیرفعال"
    )
    rot_lbl = ROTATION_LABELS.get(cfg.card_to_card_rotation_mode, cfg.card_to_card_rotation_mode)
    instr_lbl = cfg.card_to_card_instructions if cfg.card_to_card_instructions else "— (تنظیم نشده)"

    title = "💳 مدیریت پرداخت کارت‌به‌کارت و صف تأیید"
    summary_lines = [
        f"• وضعیت پرداخت کارت‌به‌کارت · {state}",
        f"• شیوهٔ چرخش کارت‌ها · {rot_lbl}",
        f"• کارت‌های فعال در چرخش · {_number(len(active_cards))} از {_number(len(all_cards))} کارت",
        f"• رسیدهای منتظر تأیید اپراتور · {_number(pending_cnt)} مورد",
        f"• متن راهنمای تکمیلی مشتری · {_shorten(instr_lbl, 90)}",
    ]
    if active_cards:
        summary_lines.append("\n🏦 وضعیت دریافتی امروز کارت‌های فعال:")
        for c in active_cards[:6]:
            used = getattr(c, "today_used_toman", 0) or 0
            lim_str = f" از {_number(c.daily_limit_toman)}" if c.daily_limit_toman > 0 else " (نامحدود)"
            summary_lines.append(
                f"• {c.bank_name} ({c.formatted_card_number}) · امروز {_number(used)}{lim_str} {TOMAN_UNIT}"
            )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    f"📥 صف رسیدهای منتظر تأیید ({_number(pending_cnt)} مورد)"
                    if pending_cnt
                    else "📥 صف رسیدهای منتظر تأیید (خالی)"
                ),
                callback_data=f"{QUEUE_LIST_PREFIX}1",
            )
        ],
    ]
    if can_manage_cards:
        rows.extend([
            [
                InlineKeyboardButton(
                    text=(
                        "🟢 کارت‌به‌کارت: فعال (لمس برای غیرفعال‌سازی)"
                        if cfg.card_to_card_enabled
                        else "🔴 کارت‌به‌کارت: غیرفعال (لمس برای فعال‌سازی)"
                    ),
                    callback_data=TOGGLE_C2C,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔀 تغییر شیوهٔ چرخش ({_shorten(rot_lbl, 30)})",
                    callback_data=CYCLE_ROTATION,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🏦 مدیریت شماره‌کارت‌های مقصد ({_number(len(all_cards))})",
                    callback_data=CARDS_LIST,
                ),
                InlineKeyboardButton(
                    text="➕ افزودن کارت جدید",
                    callback_data=CARD_ADD_ASK,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📝 ویرایش متن راهنمای مشتری",
                    callback_data=ASK_INSTRUCTIONS,
                )
            ],
        ])
    rows.append([
        InlineKeyboardButton(text="↩️ پنل مدیریت اصلی", callback_data="catalog:adm:open"),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(summary_lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_cards_list(*, notice: str = "") -> CatalogMenu:
    cards = list(cards_with_today_usage(DestinationBankCard.objects.all()).order_by("archived_at", "sort_order", "pk"))
    title = "🏦 فهرست شماره‌کارت‌های مقصد فروشگاه"
    if not cards:
        body = "هنوز هیچ شماره‌کارت مقصدی ثبت نشده است. روی «➕ افزودن کارت جدید» بزنید."
    else:
        lines = []
        for idx, c in enumerate(cards[:15], start=1):
            st = "🗄️ بایگانی" if c.archived_at else ("🟢 فعال" if c.is_active else "⏸️ متوقف")
            used = getattr(c, "today_used_toman", 0) or 0
            lim = f"سقف: {_number(c.daily_limit_toman)}" if c.daily_limit_toman > 0 else "سقف: نامحدود"
            lines.append(
                f"{_number(idx)}. {st} · {c.bank_name} · {c.formatted_card_number}\n"
                f"   به نام: {c.holder_name} · امروز: {_number(used)} ({lim})"
            )
        body = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    for c in cards[:12]:
        icon = "🗄️" if c.archived_at else ("🟢" if c.is_active else "⏸️")
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} {c.bank_name} · {c.formatted_card_number} ({_shorten(c.holder_name, 16)})",
                callback_data=f"{CARD_VIEW_PREFIX}{c.pk}",
            )
        ])
    rows.append([InlineKeyboardButton(text="➕ افزودن شماره‌کارت جدید", callback_data=CARD_ADD_ASK)])
    rows.append([
        InlineKeyboardButton(text="↩️ بازگشت به کارت‌به‌کارت", callback_data=OPEN_C2C_HUB),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_card_detail(card_id: int, *, notice: str = "") -> CatalogMenu:
    card = cards_with_today_usage(DestinationBankCard.objects.filter(pk=card_id)).first()
    if card is None:
        return render_admin_cards_list(notice="⚠️ شماره کارت مورد نظر یافت نشد.")

    title = f"🏦 مدیریت کارت · {card.bank_name}"
    st = "🗄️ بایگانی‌شده" if card.archived_at else ("🟢 فعال در چرخش" if card.is_active else "⏸️ متوقف موقت")
    used = getattr(card, "today_used_toman", 0) or 0
    cnt = getattr(card, "today_tx_count", 0) or 0
    rem = card_remaining_daily_capacity(card)
    lim_str = f"{_number(card.daily_limit_toman)} {TOMAN_UNIT}" if card.daily_limit_toman > 0 else "نامحدود (۰)"
    rem_str = f"{_number(rem)} {TOMAN_UNIT}" if rem is not None else "نامحدود"

    details = [
        f"وضعیت · {st}",
        f"نام بانک · {card.bank_name}",
        f"شماره کارت · {card.formatted_card_number}",
        f"صاحب حساب · {card.holder_name}",
        f"شماره شبا · {card.sheba_number or '—'}",
        f"سقف دریافت روزانه · {lim_str}",
        f"دریافتی امروز · {_number(used)} {TOMAN_UNIT} ({_number(cnt)} تراکنش)",
        f"ظرفیت باقی‌مانده امروز · {rem_str}",
    ]

    rows: list[list[InlineKeyboardButton]] = []
    if card.archived_at is None:
        rows.append([
            InlineKeyboardButton(
                text=("⏸️ توقف موقت این کارت در چرخش" if card.is_active else "🟢 فعال‌سازی این کارت در چرخش"),
                callback_data=f"{CARD_TOGGLE_PREFIX}{card.pk}",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                text="💰 تغییر سقف دریافت روزانه",
                callback_data=f"{CARD_LIMIT_ASK_PREFIX}{card.pk}",
            ),
            InlineKeyboardButton(
                text="🗄️ بایگانی کارت",
                callback_data=f"{CARD_ARCHIVE_PREFIX}{card.pk}",
            ),
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text="♻️ بازگردانی و فعال‌سازی کارت",
                callback_data=f"{CARD_RESTORE_PREFIX}{card.pk}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="↩️ فهرست کارت‌ها", callback_data=CARDS_LIST),
        InlineKeyboardButton(text="💳 پنل کارت‌به‌کارت", callback_data=OPEN_C2C_HUB),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(details)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_pending_queue(page: int = 1, *, notice: str = "") -> CatalogMenu:
    page = max(1, int(page))
    per_page = 6
    qs = pending_c2c_submissions_queryset()
    total = qs.count()
    items = list(qs[(page - 1) * per_page : page * per_page])

    title = f"📥 صف رسیدهای منتظر تأیید اپراتور ({_number(total)} مورد)"
    if not items:
        body = "✅ هم‌اکنون هیچ رسید پرداخت کارت‌به‌کارتی در انتظار بررسی نیست."
    else:
        lines = []
        for idx, sub in enumerate(items, start=(page - 1) * per_page + 1):
            kind_lbl = "خرید سفارش" if sub.target_kind == CardToCardSubmission.TargetKind.ORDER else "شارژ کیف‌پول"
            proof_lbl = "🖼️ عکس" if sub.receipt_photo_file_id else "🔢 کد"
            lines.append(
                f"{_number(idx)}. {sub.number} · {kind_lbl} · {_number(sub.amount_toman)} {TOMAN_UNIT} ({proof_lbl})\n"
                f"   مشتری: {_shorten(sub.customer.display_name, 24)} · کارت: {sub.bank_name_snapshot}"
            )
        body = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    for sub in items:
        kind_short = "سفارش" if sub.target_kind == CardToCardSubmission.TargetKind.ORDER else "شارژ"
        rows.append([
            InlineKeyboardButton(
                text=f"🔎 {sub.number} · {kind_short} {_number(sub.amount_toman)} {TOMAN_UNIT}",
                callback_data=f"{SUB_VIEW_PREFIX}{sub.pk}",
            )
        ])

    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="⬅️ صفحه قبل", callback_data=f"{QUEUE_LIST_PREFIX}{page - 1}"))
    if page * per_page < total:
        nav_row.append(InlineKeyboardButton(text="صفحه بعد ➡️", callback_data=f"{QUEUE_LIST_PREFIX}{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="🔄 بروزرسانی صف", callback_data=f"{QUEUE_LIST_PREFIX}{page}"),
        InlineKeyboardButton(text="↩️ پنل کارت‌به‌کارت", callback_data=OPEN_C2C_HUB),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_admin_prompt(title: str, prompt_body: str, back_callback: str, *, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt_body}" if error_notice else prompt_body
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=back_callback)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_c2c_callback_sync(
    data: str,
    *,
    telegram_id: int,
    bot_id: int,
    chat_id: int,
    message_id: int,
    is_photo_message: bool = False,
) -> dict:
    """Execute admin C2C callback in DB thread; return action dict describing menu, photo_to_send, and worker flushes."""
    try:
        if not has_bot_permission(telegram_id, SCOPE_C2C_REVIEW):
            return {"toast": ROLE_PERMISSION_DENIED_NOTICE, "alert": True}
        can_manage_cards = has_bot_permission(telegram_id, SCOPE_C2C_MANAGE_CARDS)

        if data == OPEN_C2C_HUB:
            clear_pending_admin_input(bot_id, chat_id)
            return {"menu": render_admin_c2c_hub(can_manage_cards=can_manage_cards)}

        if data in (TOGGLE_C2C, CYCLE_ROTATION, ASK_INSTRUCTIONS, CARDS_LIST, CARD_ADD_ASK) or data.startswith((
            CARD_VIEW_PREFIX,
            CARD_TOGGLE_PREFIX,
            CARD_LIMIT_ASK_PREFIX,
            CARD_ARCHIVE_PREFIX,
            CARD_RESTORE_PREFIX,
        )):
            if not can_manage_cards:
                return {"toast": ROLE_PERMISSION_DENIED_NOTICE, "alert": True}

        if data == TOGGLE_C2C:
            clear_pending_admin_input(bot_id, chat_id)
            updated = toggle_gateway_flag("card_to_card_enabled")
            word = "فعال شد 🟢" if updated.card_to_card_enabled else "غیرفعال شد 🔴"
            return {"menu": render_admin_c2c_hub(notice=f"✅ پرداخت کارت‌به‌کارت {word}")}

        if data == CYCLE_ROTATION:
            clear_pending_admin_input(bot_id, chat_id)
            updated = cycle_card_to_card_rotation_mode()
            lbl = ROTATION_LABELS.get(updated.card_to_card_rotation_mode, updated.card_to_card_rotation_mode)
            return {"menu": render_admin_c2c_hub(notice=f"✅ شیوهٔ چرخش کارت‌ها تغییر یافت به: {lbl}")}

        if data == ASK_INSTRUCTIONS:
            cache.set(pending_admin_input_key(bot_id, chat_id), ("instructions", message_id, 0, False), STATE_TTL)
            return {
                "menu": _render_admin_prompt(
                    "📝 متن راهنمای تکمیلی کارت‌به‌کارت",
                    "متن دلخواه خود را برای نمایش زیر شماره کارت مقصد وارد کنید (برای حذف متن، علامت - بفرستید):",
                    OPEN_C2C_HUB,
                )
            }

        if data == CARDS_LIST:
            clear_pending_admin_input(bot_id, chat_id)
            return {"menu": render_admin_cards_list()}

        if data == CARD_ADD_ASK:
            cache.set(pending_admin_input_key(bot_id, chat_id), ("add_card", message_id, 0, False), STATE_TTL)
            return {
                "menu": _render_admin_prompt(
                    "➕ افزودن شماره‌کارت مقصد جدید",
                    "مشخصات کارت را با جداکنندهٔ | (یا در سطرهای جداگانه) به ترتیب زیر بفرستید:\n\n"
                    "شماره کارت ۱۶ رقمی | نام بانک | نام صاحب کارت | سقف روزانه به تومان (۰=نامحدود) | شبا (اختیاری)\n\n"
                    "نمونه:\n"
                    "6104337812345678 | بانک ملت | علی رضایی | 50000000",
                    CARDS_LIST,
                )
            }

        if data.startswith(CARD_VIEW_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            cid = int(data[len(CARD_VIEW_PREFIX) :])
            return {"menu": render_admin_card_detail(cid)}

        if data.startswith(CARD_TOGGLE_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            cid = int(data[len(CARD_TOGGLE_PREFIX) :])
            c = toggle_destination_bank_card(cid)
            word = "فعال شد 🟢" if c.is_active else "متوقف شد ⏸️"
            return {"menu": render_admin_card_detail(cid, notice=f"✅ کارت در چرخش {word}")}

        if data.startswith(CARD_LIMIT_ASK_PREFIX):
            cid = int(data[len(CARD_LIMIT_ASK_PREFIX) :])
            cache.set(pending_admin_input_key(bot_id, chat_id), ("card_limit", message_id, cid, False), STATE_TTL)
            return {
                "menu": _render_admin_prompt(
                    "💰 تنظیم سقف دریافت روزانهٔ کارت",
                    "سقف دریافت روزانهٔ این کارت را به تومان وارد کنید (عدد ۰ = بدون سقف روزانه):",
                    f"{CARD_VIEW_PREFIX}{cid}",
                )
            }

        if data.startswith(CARD_ARCHIVE_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            cid = int(data[len(CARD_ARCHIVE_PREFIX) :])
            archive_destination_bank_card(cid)
            return {"menu": render_admin_card_detail(cid, notice="🗄️ کارت بایگانی شد و از چرخش خارج گردید.")}

        if data.startswith(CARD_RESTORE_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            cid = int(data[len(CARD_RESTORE_PREFIX) :])
            restore_destination_bank_card(cid)
            return {"menu": render_admin_card_detail(cid, notice="♻️ کارت بازگردانی و در چرخش فعال شد.")}

        if data.startswith(QUEUE_LIST_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            raw_p = data[len(QUEUE_LIST_PREFIX) :]
            page = int(raw_p) if raw_p.isdecimal() else 1
            return {"menu": render_admin_pending_queue(page)}

        if data.startswith(SUB_VIEW_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            sub_id = int(data[len(SUB_VIEW_PREFIX) :])
            sub = CardToCardSubmission.objects.select_related(
                "customer", "order", "wallet_topup", "destination_card"
            ).filter(pk=sub_id).first()
            if sub is None:
                return {"menu": render_admin_pending_queue(1, notice="⚠️ رسید مورد نظر یافت نشد.")}
            txt = format_operator_submission_summary(sub)
            mk = build_operator_review_markup(sub, include_back_to_queue=True)
            return {"menu": CatalogMenu(txt, mk)}

        if data.startswith(SUB_PHOTO_PREFIX):
            sub_id = int(data[len(SUB_PHOTO_PREFIX) :])
            sub = CardToCardSubmission.objects.select_related(
                "customer", "order", "wallet_topup", "destination_card"
            ).filter(pk=sub_id).first()
            if sub is None or not sub.receipt_photo_file_id:
                return {"toast": "تصویری برای این رسید ثبت نشده است.", "alert": True}
            return {
                "send_photo": sub.receipt_photo_file_id,
                "photo_caption": format_operator_submission_summary(sub)[:1024],
                "photo_markup": build_operator_review_markup(sub, include_back_to_queue=False),
            }

        if data.startswith(APPROVE_PREFIX):
            clear_pending_admin_input(bot_id, chat_id)
            sub_id = int(data[len(APPROVE_PREFIX) :])
            res = approve_card_to_card_submission(
                submission_id=sub_id,
                actor_telegram_id=telegram_id,
            )
            sub = res.submission
            toast = (
                "✅ پرداخت تأیید شد و تحویل سفارش/شارژ انجام گردید!"
                if res.changed
                else "این رسید قبلاً تأیید شده است."
            )
            txt = format_operator_submission_summary(
                sub,
                header=f"✅ تأیید و تکمیل شد (توسط ادمین {telegram_id})",
            )
            mk = build_operator_review_markup(sub, include_back_to_queue=not is_photo_message)
            is_order = sub.target_kind == CardToCardSubmission.TargetKind.ORDER
            return {
                "menu": CatalogMenu(txt, mk),
                "toast": toast,
                "flush_customer_notifs": True,
                "flush_delivery": bool(res.changed and is_order and sub.order and not sub.order.is_manual_fulfillment and not sub.order.is_supplier_fulfillment),
                "flush_supplier": bool(res.changed and is_order and sub.order and sub.order.is_supplier_fulfillment),
                "flush_alerts": bool(res.changed),
            }

        if data.startswith(REJECT_ASK_PREFIX):
            sub_id = int(data[len(REJECT_ASK_PREFIX) :])
            sub = CardToCardSubmission.objects.select_related("customer", "order", "wallet_topup").filter(pk=sub_id).first()
            if sub is None:
                return {"toast": "رسید مورد نظر یافت نشد.", "alert": True}
            if sub.status != CardToCardSubmission.Status.PENDING_REVIEW:
                return {"toast": f"این رسید قبلاً تعیین تکلیف شده است ({sub.get_status_display()}).", "alert": True}

            if is_photo_message:
                # Keep the photo visible above and send a clean reply prompt message for typing the rejection reason.
                return {
                    "send_reject_prompt_for": sub.pk,
                    "prompt_text": (
                        f"❌ رد رسید کارت‌به‌کارت {sub.number} ({_number(sub.amount_toman)} {TOMAN_UNIT})\n\n"
                        f"لطفاً علت رد پرداخت را در یک پیام بنویسید تا برای مشتری ارسال و رزرو موجودی آزاد شود:"
                    ),
                    "source_photo_msg_id": message_id,
                }
            cache.set(pending_admin_input_key(bot_id, chat_id), ("reject_reason", message_id, sub.pk, 0), STATE_TTL)
            return {
                "menu": _render_admin_prompt(
                    f"❌ علت رد رسید {sub.number}",
                    "لطفاً علت رد پرداخت را در یک پیام بنویسید تا برای مشتری ارسال و رزرو موجودی آزاد شود:",
                    f"{SUB_VIEW_PREFIX}{sub.pk}",
                )
            }

        return {"menu": render_admin_c2c_hub(can_manage_cards=can_manage_cards)}
    except ValidationError as exc:
        return {"toast": " ".join(exc.messages), "alert": True}
    finally:
        connections.close_all()


def apply_typed_admin_c2c_input_sync(
    raw_text: str,
    *,
    pending_state: tuple,
    telegram_id: int,
    bot_id: int,
    chat_id: int,
) -> dict:
    """Process admin typed input for adding cards, setting daily limit, instructions, or rejection reason."""
    mode, target_msg_id, extra_id, source_photo_msg_id = pending_state
    try:
        can_manage_cards = has_bot_permission(telegram_id, SCOPE_C2C_MANAGE_CARDS)
        if mode in ("instructions", "card_limit", "add_card") and not can_manage_cards:
            clear_pending_admin_input(bot_id, chat_id)
            return {
                "target_msg_id": target_msg_id,
                "menu": render_admin_c2c_hub(
                    notice=ROLE_PERMISSION_DENIED_NOTICE,
                    can_manage_cards=False,
                ),
            }
        if mode == "instructions":
            set_card_to_card_instructions(raw_text)
            clear_pending_admin_input(bot_id, chat_id)
            return {
                "target_msg_id": target_msg_id,
                "menu": render_admin_c2c_hub(notice="✅ متن راهنمای کارت‌به‌کارت بروزرسانی شد."),
            }

        if mode == "card_limit":
            try:
                card = update_destination_card_daily_limit(extra_id, raw_text)
            except ValidationError as exc:
                return {
                    "target_msg_id": target_msg_id,
                    "menu": _render_admin_prompt(
                        "💰 تنظیم سقف دریافت روزانهٔ کارت",
                        "سقف دریافت روزانهٔ این کارت را به تومان وارد کنید (عدد ۰ = بدون سقف روزانه):",
                        f"{CARD_VIEW_PREFIX}{extra_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                }
            clear_pending_admin_input(bot_id, chat_id)
            lim_txt = f"{_number(card.daily_limit_toman)} {TOMAN_UNIT}" if card.daily_limit_toman > 0 else "نامحدود"
            return {
                "target_msg_id": target_msg_id,
                "menu": render_admin_card_detail(card.pk, notice=f"✅ سقف روزانه روی {lim_txt} تنظیم شد."),
            }

        if mode == "add_card":
            sep = "|" if "|" in (raw_text or "") else "\n"
            parts = [p.strip() for p in (raw_text or "").split(sep) if p.strip()]
            if len(parts) < 3:
                return {
                    "target_msg_id": target_msg_id,
                    "menu": _render_admin_prompt(
                        "➕ افزودن شماره‌کارت مقصد جدید",
                        "لطفاً حداقل ۳ بخش «شماره کارت ۱۶ رقمی | نام بانک | نام صاحب کارت» را وارد کنید:\n"
                        "نمونه: 6104337812345678 | بانک ملت | علی رضایی | 50000000",
                        CARDS_LIST,
                        error_notice="تعداد فیلدهای واردشده کافی نیست.",
                    ),
                }
            card_num, bank_name, holder_name = parts[0], parts[1], parts[2]
            daily_lim = parts[3] if len(parts) >= 4 else "0"
            sheba = parts[4] if len(parts) >= 5 else ""
            try:
                card = create_destination_bank_card(
                    card_number=card_num,
                    bank_name=bank_name,
                    holder_name=holder_name,
                    daily_limit_toman=daily_lim,
                    sheba_number=sheba,
                )
            except ValidationError as exc:
                err = " ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return {
                    "target_msg_id": target_msg_id,
                    "menu": _render_admin_prompt(
                        "➕ افزودن شماره‌کارت مقصد جدید",
                        "شماره کارت ۱۶ رقمی | نام بانک | نام صاحب کارت | سقف روزانه (۰=نامحدود) | شبا (اختیاری)",
                        CARDS_LIST,
                        error_notice=err,
                    ),
                }
            clear_pending_admin_input(bot_id, chat_id)
            return {
                "target_msg_id": target_msg_id,
                "menu": render_admin_card_detail(card.pk, notice="✅ شماره‌کارت جدید ثبت و در چرخش فعال شد."),
            }

        if mode == "reject_reason":
            try:
                res = reject_card_to_card_submission(
                    submission_id=extra_id,
                    reason=raw_text,
                    actor_telegram_id=telegram_id,
                )
            except ValidationError as exc:
                return {
                    "target_msg_id": target_msg_id,
                    "menu": _render_admin_prompt(
                        "❌ علت رد رسید کارت‌به‌کارت",
                        "لطفاً علت رد پرداخت را بنویسید (حداقل ۲ تا ۴۰۰ نویسه):",
                        f"{SUB_VIEW_PREFIX}{extra_id}",
                        error_notice=" ".join(exc.messages),
                    ),
                }
            clear_pending_admin_input(bot_id, chat_id)
            sub = res.submission
            rejected_summary = format_operator_submission_summary(
                sub,
                header=f"❌ رد شد (توسط ادمین {telegram_id})",
            )
            mk = build_operator_review_markup(sub, include_back_to_queue=True)
            return {
                "target_msg_id": target_msg_id,
                "menu": CatalogMenu(rejected_summary, mk),
                "source_photo_msg_id": source_photo_msg_id,
                "photo_rejected_caption": rejected_summary[:1024],
                "flush_customer_notifs": True,
            }

        clear_pending_admin_input(bot_id, chat_id)
        return {"target_msg_id": target_msg_id, "menu": render_admin_c2c_hub()}
    finally:
        connections.close_all()
