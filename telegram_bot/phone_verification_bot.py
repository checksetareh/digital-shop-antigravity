"""Telegram Share-Contact anti-fraud phone verification flow + in-bot /phone admin panel."""

from __future__ import annotations

from dataclasses import dataclass

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
)
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections

from catalog.models import TOMAN_UNIT
from orders.gateways import get_gateway_runtime_config
from orders.phone_verification import (
    customer_satisfies_phone_policy,
    cycle_phone_verification_scope,
    phone_scope_label,
    phone_verification_summary_stats,
    set_phone_verification_min_toman,
    toggle_phone_verification_enabled,
    toggle_phone_verification_iran_only,
    verify_customer_telegram_contact,
)
from orders.services import get_or_update_customer
from .catalog import ACCOUNT, CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


BUYER_PV_PREFIX = "catalog:pv:"
BUYER_PV_OPEN = BUYER_PV_PREFIX + "open"
BUYER_PV_CANCEL = BUYER_PV_PREFIX + "cancel"

ADMIN_PV_PREFIX = "catalog:adm:pv:"
OPEN_ADMIN_PV_HUB = ADMIN_PV_PREFIX + "hub"
ADMIN_PV_TOGGLE_ENABLED = ADMIN_PV_PREFIX + "tgl:en"
ADMIN_PV_TOGGLE_IRAN = ADMIN_PV_PREFIX + "tgl:ir"
ADMIN_PV_CYCLE_SCOPE = ADMIN_PV_PREFIX + "cyc:sc"
ADMIN_PV_ASK_MIN = ADMIN_PV_PREFIX + "ask:min"

ADMIN_PANEL_CALLBACK = "catalog:adm:open"
OPEN_USERS_HUB_CALLBACK = "catalog:adm:usr:hub"

SHARE_CONTACT_BUTTON_TEXT = "📱 ارسال و تأیید شماره موبایل من"
PRIVATE_PV_NOTICE = "تأیید شماره موبایل فقط در گفت‌وگوی خصوصی خودتان با ربات انجام می‌شود."
STATE_TTL = 1800


@dataclass(frozen=True, slots=True)
class PhoneVerificationPromptEnvelope:
    """Instructs the transport to edit the inline menu and pop up the official Telegram Share Contact keyboard."""

    inline_menu: CatalogMenu
    reply_keyboard_text: str
    reply_keyboard_markup: ReplyKeyboardMarkup
    resume_callback: str


@dataclass(frozen=True, slots=True)
class ContactVerificationOutcome:
    """Outcome of processing a `Message.contact` update in private chat."""

    verified: bool
    reply_text: str
    remove_reply_keyboard: bool
    reply_markup: ReplyKeyboardMarkup | ReplyKeyboardRemove
    target_message_id: int | None = None
    resume_callback: str | None = None


def pending_buyer_phone_key(bot_id: int, chat_id: int) -> str:
    return f"store-phone-verif:buyer:{bot_id}:{chat_id}"


def clear_pending_buyer_phone(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_buyer_phone_key(bot_id, chat_id))


def pending_admin_phone_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-phone-verif:admin:{bot_id}:{chat_id}"


def clear_pending_admin_phone_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_phone_input_key(bot_id, chat_id))


def build_share_contact_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=SHARE_CONTACT_BUTTON_TEXT, request_contact=True)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="روی دکمهٔ پایین برای اشتراک شماره کلیک کنید…",
    )


def build_phone_verification_prompt_envelope(
    *,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    resume_callback: str = HOME,
    reason_text: str = "",
) -> PhoneVerificationPromptEnvelope:
    try:
        cfg = get_gateway_runtime_config()
        safe_resume = resume_callback if isinstance(resume_callback, str) and resume_callback else HOME
        cache.set(
            pending_buyer_phone_key(bot_id, chat_id),
            (target_message_id, safe_resume),
            STATE_TTL,
        )

        title = "🔐 احراز هویت یک‌بارهٔ شماره موبایل"
        iran_rule = (
            "• فقط شماره موبایل اپراتورهای ایران (+989...) پذیرفته می‌شود و شماره‌های مجازی یا خارجی مجاز نیستند.\n"
            if cfg.phone_verification_iran_only
            else ""
        )
        lead = reason_text.strip() or (
            "برای امنیت پرداخت و جلوگیری از سوءاستفاده با کارت‌های بانکی غیرمجاز، "
            "لطفاً شماره موبایل اکانت تلگرام خود را تأیید کنید."
        )
        guide = (
            f"{iran_rule}"
            "• این تأیید فقط یک‌بار برای همیشه انجام می‌شود و در خریدهای بعدی تکرار نخواهد شد.\n"
            "• تایپ دستی شماره یا فوروارد مخاطب پذیرفته نمی‌شود؛ فقط کافی است روی دکمهٔ رسمی "
            f"«{SHARE_CONTACT_BUTTON_TEXT}» در کیبورد پایین صفحه بزنید."
        )
        rows = [
            [InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=BUYER_PV_CANCEL)],
            [_button(HOME_LABEL, HOME)],
        ]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        inline_menu = CatalogMenu(
            _message(title, lead, guide),
            InlineKeyboardMarkup(inline_keyboard=rows),
            [bold],
        )
        reply_kb_text = (
            f"👇 لطفاً روی دکمهٔ «{SHARE_CONTACT_BUTTON_TEXT}» در پایین صفحه بزنید و در پنجرهٔ تلگرام گزینهٔ Share / اشتراک‌گذاری را تأیید کنید:"
        )
        return PhoneVerificationPromptEnvelope(
            inline_menu=inline_menu,
            reply_keyboard_text=reply_kb_text,
            reply_keyboard_markup=build_share_contact_reply_keyboard(),
            resume_callback=safe_resume,
        )
    finally:
        connections.close_all()


def pop_cancelled_buyer_phone_resume(bot_id: int, chat_id: int) -> str:
    pending = cache.get(pending_buyer_phone_key(bot_id, chat_id))
    clear_pending_buyer_phone(bot_id, chat_id)
    if isinstance(pending, tuple) and len(pending) >= 2 and isinstance(pending[1], str) and pending[1]:
        return pending[1]
    return ACCOUNT


def check_already_verified_for_account_sync(*, user: User) -> tuple[bool, str]:
    try:
        customer = get_or_update_customer(
            telegram_id=user.id, display_name=user.full_name, username=user.username,
        )
        cfg = get_gateway_runtime_config()
        if customer_satisfies_phone_policy(customer, cfg=cfg):
            badge = customer.masked_verified_phone or "معافیت ویژه"
            return True, f"✅ شماره موبایل حساب شما قبلاً تأیید شده است ({badge})."
        return False, ""
    finally:
        connections.close_all()


def process_buyer_shared_contact_sync(
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    contact_user_id: int | None,
    raw_phone_number: str | None,
    is_forwarded: bool,
) -> ContactVerificationOutcome:
    """Validate and persist a Telegram `Message.contact`, returning keyboard cleanup + resume target."""
    try:
        pending = cache.get(pending_buyer_phone_key(bot_id, chat_id))
        target_msg_id = pending[0] if (isinstance(pending, tuple) and len(pending) >= 2) else None
        resume_cb = pending[1] if (isinstance(pending, tuple) and len(pending) >= 2) else ACCOUNT

        customer = get_or_update_customer(
            telegram_id=user.id,
            display_name=user.full_name,
            username=user.username,
        )
        try:
            verified_customer = verify_customer_telegram_contact(
                customer=customer,
                sender_telegram_id=user.id,
                contact_user_id=contact_user_id,
                raw_phone_number=raw_phone_number,
                is_forwarded=is_forwarded,
            )
        except ValidationError as exc:
            err_msg = " ".join(exc.messages)
            if pending:
                return ContactVerificationOutcome(
                    verified=False,
                    reply_text=(
                        f"❌ {err_msg}\n\n"
                        f"برای تلاش با همین اکانت از دکمهٔ «{SHARE_CONTACT_BUTTON_TEXT}» استفاده کنید، "
                        "یا از منوی بالا روی «↩️ انصراف و بازگشت» بزنید."
                    ),
                    remove_reply_keyboard=False,
                    reply_markup=build_share_contact_reply_keyboard(),
                )
            return ContactVerificationOutcome(
                verified=False,
                reply_text=f"❌ {err_msg}",
                remove_reply_keyboard=True,
                reply_markup=ReplyKeyboardRemove(remove_keyboard=True),
            )

        clear_pending_buyer_phone(bot_id, chat_id)
        from . import admin_panel, bot_commands

        is_adm = admin_panel.is_authorized_bot_admin(user.id)
        restored_kb = bot_commands.build_persistent_main_keyboard(is_admin=is_adm)
        post_markup = restored_kb if restored_kb is not None else ReplyKeyboardRemove(remove_keyboard=True)
        masked = verified_customer.masked_verified_phone
        next_hint = (
            "منوی پرداخت شما به‌روز شد؛ اکنون می‌توانید دکمهٔ پرداخت مورد نظر خود را لمس کنید."
            if resume_cb != ACCOUNT
            else "وضعیت تأیید شماره موبایل در بخش «👤 حساب من» ثبت شد."
        )
        return ContactVerificationOutcome(
            verified=True,
            reply_text=f"✅ شماره موبایل شما ({masked}) با موفقیت تأیید شد!\n{next_hint}",
            remove_reply_keyboard=True,
            reply_markup=post_markup,
            target_message_id=target_msg_id,
            resume_callback=resume_cb,
        )
    finally:
        connections.close_all()


def build_manual_typed_phone_rejection_text() -> str:
    return (
        "⚠️ تایپ دستی شماره موبایل به دلایل امنیتی پذیرفته نمی‌شود.\n"
        f"لطفاً فقط روی دکمهٔ رسمی «{SHARE_CONTACT_BUTTON_TEXT}» در کیبورد پایین صفحه بزنید "
        "(یا در پیام بالا روی «↩️ انصراف و بازگشت» کلیک کنید)."
    )


def is_forwarded_telegram_message(message: Message) -> bool:
    return bool(
        getattr(message, "forward_origin", None) is not None
        or getattr(message, "forward_from", None) is not None
        or getattr(message, "forward_sender_name", None) is not None
        or getattr(message, "forward_date", None) is not None
    )


# ---------------------------------------------------------------------------
# In-Bot Admin Panel (/phone & catalog:adm:pv:*)
# ---------------------------------------------------------------------------


def render_admin_phone_verification_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    stats = phone_verification_summary_stats()
    title = "📱 تنظیمات احراز هویت شماره موبایل (ضدتقلب)"

    enabled_str = "🟢 فعال" if cfg.phone_verification_enabled else "🔴 غیرفعال"
    iran_str = (
        "🇮🇷 فعال — فقط موبایل اپراتورهای ایران (+989...)"
        if cfg.phone_verification_iran_only
        else "🌍 غیرفعال — همهٔ شماره‌های معتبر بین‌المللی"
    )
    scope_str = phone_scope_label(cfg.phone_verification_scope)
    min_str = (
        f"از {_number(cfg.phone_verification_min_toman)} {TOMAN_UNIT} به بالا"
        if cfg.phone_verification_min_toman and cfg.phone_verification_min_toman > 0
        else "همهٔ مبالغ (از ۱ تومان به بالا)"
    )

    body = "\n".join([
        f"• وضعیت سیستم احراز موبایل · {enabled_str}",
        f"• فیلتر شماره موبایل ایران · {iran_str}",
        f"• روش‌های پرداخت مشمول · {scope_str}",
        f"• حداقل مبلغ تراکنش مشمول · {min_str}",
        "",
        f"📊 آمار مشتریان فروشگاه (از {_number(stats['total_customers'])} کاربر):",
        f"• دارای شماره موبایل تأییدشده · {_number(stats['verified_count'])} نفر",
        f"• دارای معافیت دستی مدیریت · {_number(stats['exempt_count'])} نفر",
    ])
    hint = (
        "تأیید شماره از طریق دکمهٔ رسمی Share Contact تلگرام انجام می‌شود؛ تایپ دستی، مخاطب ذخیره‌شدهٔ دیگران "
        "و پیام‌های فورواردشده به‌صورت خودکار مسدود هستند."
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 احراز موبایل پیش از پرداخت: فعال (لمس برای خاموش)"
                    if cfg.phone_verification_enabled
                    else "🔴 احراز موبایل پیش از پرداخت: غیرفعال (لمس برای روشن)"
                ),
                callback_data=ADMIN_PV_TOGGLE_ENABLED,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🇮🇷 فقط موبایل ایران (+989...): فعال"
                    if cfg.phone_verification_iran_only
                    else "🌍 پذیرش شماره‌های غیرایرانی: مجاز (لمس برای الزام +989)"
                ),
                callback_data=ADMIN_PV_TOGGLE_IRAN,
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 تغییر روش‌های پرداخت مشمول",
                callback_data=ADMIN_PV_CYCLE_SCOPE,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"💰 حداقل مبلغ مشمول ({_number(cfg.phone_verification_min_toman)} {TOMAN_UNIT})"
                    if cfg.phone_verification_min_toman and cfg.phone_verification_min_toman > 0
                    else "💰 تعیین حداقل مبلغ تراکنش (فعلی: همهٔ مبالغ)"
                ),
                callback_data=ADMIN_PV_ASK_MIN,
            )
        ],
        [
            InlineKeyboardButton(
                text="👥 مدیریت معافیت و شماره‌های کاربران (/users)",
                callback_data=OPEN_USERS_HUB_CALLBACK,
            )
        ],
        [_button("↩️ پنل مدیریت", ADMIN_PANEL_CALLBACK), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body, hint), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_admin_min_toman_prompt(*, error_message: str = "") -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    title = "💰 تعیین حداقل مبلغ تراکنش برای الزام احراز موبایل"
    cur = (
        f"{_number(cfg.phone_verification_min_toman)} {TOMAN_UNIT}"
        if cfg.phone_verification_min_toman and cfg.phone_verification_min_toman > 0
        else "۰ (الزام برای همهٔ مبالغ)"
    )
    body = (
        f"مقدار فعلی · {cur}\n\n"
        f"حداقل مبلغ تراکنش را به {TOMAN_UNIT} ارسال کنید:\n"
        "• عدد 0 بفرستید تا برای همهٔ مبالغ الزامی باشد.\n"
        "• یا مثلاً 200000 بفرستید تا فقط خریدها و شارژهای ۲۰۰ هزار تومان به بالا نیاز به احراز موبایل داشته باشند."
    )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", OPEN_ADMIN_PV_HUB), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_phone_verification_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_ADMIN_PV_HUB:
        clear_pending_admin_phone_input(bot_id, chat_id)
        return render_admin_phone_verification_hub()

    if data == ADMIN_PV_TOGGLE_ENABLED:
        clear_pending_admin_phone_input(bot_id, chat_id)
        updated = toggle_phone_verification_enabled()
        word = "فعال شد 🟢" if updated.phone_verification_enabled else "غیرفعال شد 🔴"
        return render_admin_phone_verification_hub(notice=f"✅ احراز هویت شماره موبایل پیش از پرداخت {word}")

    if data == ADMIN_PV_TOGGLE_IRAN:
        clear_pending_admin_phone_input(bot_id, chat_id)
        updated = toggle_phone_verification_iran_only()
        word = (
            "فعال شد (فقط موبایل ایران +989...) 🇮🇷"
            if updated.phone_verification_iran_only
            else "غیرفعال شد (شماره‌های بین‌المللی نیز مجازند) 🌍"
        )
        return render_admin_phone_verification_hub(notice=f"✅ فیلتر شماره موبایل ایران {word}")

    if data == ADMIN_PV_CYCLE_SCOPE:
        clear_pending_admin_phone_input(bot_id, chat_id)
        updated = cycle_phone_verification_scope()
        return render_admin_phone_verification_hub(
            notice=f"✅ روش‌های مشمول تغییر کرد به: {phone_scope_label(updated.phone_verification_scope)}"
        )

    if data == ADMIN_PV_ASK_MIN:
        cache.set(pending_admin_phone_input_key(bot_id, chat_id), ("min_toman", message_id), STATE_TTL)
        return _render_admin_min_toman_prompt()

    return render_admin_phone_verification_hub()


def apply_typed_admin_phone_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    try:
        mode = pending_state[0]
        if mode == "min_toman":
            try:
                updated = set_phone_verification_min_toman(raw_text)
            except ValidationError as exc:
                return _render_admin_min_toman_prompt(error_message=" ".join(exc.messages))
            clear_pending_admin_phone_input(bot_id, chat_id)
            if updated.phone_verification_min_toman > 0:
                msg = f"✅ حداقل مبلغ احراز موبایل روی {_number(updated.phone_verification_min_toman)} {TOMAN_UNIT} تنظیم شد."
            else:
                msg = "✅ احراز موبایل برای همهٔ مبالغ تراکنش فعال شد."
            return render_admin_phone_verification_hub(notice=msg)

        clear_pending_admin_phone_input(bot_id, chat_id)
        return render_admin_phone_verification_hub()
    finally:
        connections.close_all()
