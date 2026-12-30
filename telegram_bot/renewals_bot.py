"""Buyer 1-click subscription renewal flow and in-bot /renewals admin control panel."""

import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.signing import b62_decode, b62_encode
from django.db import connections

from catalog.models import MAX_RENEWAL_DAYS_BEFORE, ProductPlan
from catalog.selectors import (
    get_storefront_config,
    toggle_storefront_flag,
    update_storefront_renewal_numbers,
)
from orders.models import Order
from orders.renewals import (
    enqueue_due_subscription_renewal_reminders,
    get_renewal_summary_stats,
    prepare_renewal_coupon_for_order,
)
from . import customer_input_checkout, discount_checkout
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


BUYER_RENEW_PREFIX = "catalog:ren:"
RENEW_ORDER_PREFIX = BUYER_RENEW_PREFIX + "ord:"
PRIVATE_RENEW_NOTICE = "تمدید اشتراک فقط در گفت‌وگوی خصوصی خودتان با ربات مجاز است."

ADMIN_REN_PREFIX = "catalog:adm:ren:"
OPEN_ADMIN_RENEWALS_HUB = ADMIN_REN_PREFIX + "hub"
ADMIN_REN_TOGGLE_PREFIX = ADMIN_REN_PREFIX + "tg:"
ADMIN_REN_ASK_DAYS = ADMIN_REN_PREFIX + "ask_days"
ADMIN_REN_ASK_DISC = ADMIN_REN_PREFIX + "ask_disc"
ADMIN_REN_RUN_NOW = ADMIN_REN_PREFIX + "run"

INPUT_TTL = 1800
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def pending_admin_renewal_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-adm-renew:input:{bot_id}:{chat_id}"


def clear_pending_admin_renewal_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_renewal_input_key(bot_id, chat_id))


def _decode_order_id(token: str) -> int | None:
    if not token or len(token) > 11 or not token.isalnum():
        return None
    try:
        oid = b62_decode(token)
    except Exception:
        return None
    return oid if isinstance(oid, int) and 0 < oid <= MAX_OBJECT_ID else None


def prepare_buyer_one_click_renewal(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> tuple[str | None, str, CatalogMenu | None]:
    """Prepare pre-filled input & optional renewal coupon; return (plan_callback, flash_notice, fallback_menu)."""
    if not data.startswith(RENEW_ORDER_PREFIX):
        return None, "", render_zibal_notice("درخواست تمدید معتبر نیست.", PURCHASES)
    order_id = _decode_order_id(data[len(RENEW_ORDER_PREFIX):])
    if order_id is None:
        return None, "", render_zibal_notice("سفارش مورد نظر یافت نشد.", PURCHASES)

    order = (
        Order.objects.select_related("customer", "settlement", "plan__product")
        .filter(pk=order_id, customer__telegram_id=user.id, status=Order.Status.CONFIRMED)
        .first()
    )
    if order is None:
        return None, "", render_zibal_notice("سفارش مورد نظر برای تمدید یافت نشد.", PURCHASES)

    sellable_plan = (
        ProductPlan.objects.sellable()
        .select_related("product")
        .filter(pk=order.plan_id)
        .first()
        if order.plan_id
        else None
    )
    if sellable_plan is None:
        if order.plan_id and order.plan and ProductPlan.objects.sellable().filter(product_id=order.plan.product_id).exists():
            return f"catalog:product:{order.plan.product_id}", "ℹ️ پلن قبلی تغییر کرده است؛ پلن جدید مورد نظر را انتخاب کنید.", None
        return (
            None,
            "",
            render_zibal_notice(
                "این پلن در حال حاضر برای تمدید در ویترین فعال نیست. لطفاً از صفحهٔ اول محصول جایگزین را انتخاب کنید.",
                HOME,
            ),
        )

    notices: list[str] = ["🔄 آمادهٔ تمدید سریع اشتراک"]
    if sellable_plan.requires_customer_input and (order.customer_input or "").strip():
        cache.set(
            customer_input_checkout.saved_input_key(bot_id, user.id, sellable_plan.pk),
            order.customer_input.strip(),
            customer_input_checkout.INPUT_TTL,
        )
        notices.append("✅ مشخصات اکانت سفارش قبلی شما خودکار جای‌گذاری شد (در صورت نیاز قابل ویرایش است).")

    cfg = get_storefront_config()
    if cfg.renewal_discount_percent > 0:
        coupon = prepare_renewal_coupon_for_order(order, discount_percent=cfg.renewal_discount_percent)
        if coupon is not None:
            cache.set(
                discount_checkout.active_coupon_key(bot_id, user.id, message_id),
                (sellable_plan.pk, coupon.code),
                discount_checkout.COUPON_TTL,
            )
            notices.append(f"🎁 {_number(cfg.renewal_discount_percent)}٪ تخفیف ویژهٔ تمدید سریع به‌صورت خودکار اعمال شد!")

    return f"catalog:plan:{sellable_plan.pk}", "\n".join(notices), None


# ---------------------------------------------------------------------------
# In-Bot Admin Renewal Control Hub (/renewals)
# ---------------------------------------------------------------------------


def render_admin_renewals_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    stats = get_renewal_summary_stats()
    title = "⏰ مدیریت یادآور انقضای اشتراک و تمدید سریع"

    rem_state = "🟢 فعال" if cfg.renewal_reminders_enabled else "🔴 غیرفعال"
    btn_state = "🟢 نمایش داده می‌شود" if cfg.renewal_purchase_button_enabled else "🔴 پنهان در ربات"
    exp_day_state = "🟢 فعال" if cfg.renewal_notify_on_expiry_day else "🔴 غیرفعال"
    disc_state = (
        f"🎁 {_number(cfg.renewal_discount_percent)}٪ تخفیف خودکار"
        if cfg.renewal_discount_percent > 0
        else "⚪ بدون تخفیف اضافه (۰٪)"
    )

    body = (
        f"• ارسال پیام یادآوری پیش از انقضا · {rem_state}\n"
        f"• زمان ارسال یادآور اول · {_number(cfg.renewal_days_before)} روز پیش از پایان اعتبار\n"
        f"• ارسال یادآور دوم در روز پایان اشتراک · {exp_day_state}\n"
        f"• دکمهٔ «🔄 تمدید سریع» در جزئیات خریدهای مشتری · {btn_state}\n"
        f"• تخفیف تشویقی تمدید سریع · {disc_state}\n\n"
        f"📊 آمار یادآورهای ثبت‌شده · کل: {_number(stats['total_reminders'])} "
        f"(ارسال‌شده: {_number(stats['delivered_reminders'])} · در صف: {_number(stats['pending_reminders'])})\n\n"
        f"💡 نکته: اگر بخواهید قابلیت یادآوری یا دکمهٔ تمدید در ربات به کاربران نمایش داده نشود، "
        f"کافی است دکمهٔ مربوطه در زیر را لمس کنید تا بلافاصله خاموش شود."
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🔴 خاموش‌کردن ارسال خودکار یادآور انقضا"
                    if cfg.renewal_reminders_enabled
                    else "🟢 روشن‌کردن ارسال خودکار یادآور انقضا"
                ),
                callback_data=f"{ADMIN_REN_TOGGLE_PREFIX}rem",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🔴 پنهان‌کردن دکمهٔ تمدید در «خریدهای من»"
                    if cfg.renewal_purchase_button_enabled
                    else "🟢 نمایش دکمهٔ تمدید سریع در «خریدهای من»"
                ),
                callback_data=f"{ADMIN_REN_TOGGLE_PREFIX}btn",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🔴 خاموش‌کردن یادآور روز پایان اعتبار"
                    if cfg.renewal_notify_on_expiry_day
                    else "🟢 روشن‌کردن یادآور روز پایان اعتبار"
                ),
                callback_data=f"{ADMIN_REN_TOGGLE_PREFIX}expday",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"📅 تغییر روز یادآوری ({_number(cfg.renewal_days_before)} روز قبل)",
                callback_data=ADMIN_REN_ASK_DAYS,
            ),
            InlineKeyboardButton(
                text=f"🎁 تخفیف تمدید ({_number(cfg.renewal_discount_percent)}٪)",
                callback_data=ADMIN_REN_ASK_DISC,
            ),
        ],
        [
            InlineKeyboardButton(
                text="▶️ بررسی فوری اشتراک‌های در آستانهٔ انقضا",
                callback_data=ADMIN_REN_RUN_NOW,
            )
        ],
        [
            InlineKeyboardButton(text="🎛️ کلیدهای امکانات ربات", callback_data="catalog:adm:feat:hub"),
            InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
        ],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_admin_renewal_prompt(*, title: str, prompt: str, error_notice: str = "") -> CatalogMenu:
    sections = [s for s in (f"❌ {error_notice}" if error_notice else "", prompt) if s]
    rows = [
        [
            InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_ADMIN_RENEWALS_HUB),
            _button(HOME_LABEL, HOME),
        ]
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_renewals_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_ADMIN_RENEWALS_HUB:
        clear_pending_admin_renewal_input(bot_id, chat_id)
        return render_admin_renewals_hub()

    if data.startswith(ADMIN_REN_TOGGLE_PREFIX):
        clear_pending_admin_renewal_input(bot_id, chat_id)
        key = data[len(ADMIN_REN_TOGGLE_PREFIX):]
        flag_map = {
            "rem": ("renewal_reminders_enabled", "ارسال خودکار یادآور انقضای اشتراک"),
            "btn": ("renewal_purchase_button_enabled", "نمایش دکمهٔ تمدید سریع در خریدهای مشتری"),
            "expday": ("renewal_notify_on_expiry_day", "ارسال یادآور روز پایان اعتبار"),
        }
        if key not in flag_map:
            return render_admin_renewals_hub(notice="گزینهٔ مورد نظر یافت نشد.")
        field_name, label = flag_map[key]
        updated = toggle_storefront_flag(field_name)
        new_val = getattr(updated, field_name)
        return render_admin_renewals_hub(
            notice=f"✅ {label} اکنون {'فعال شد' if new_val else 'غیرفعال (پنهان) شد'}."
        )

    if data == ADMIN_REN_ASK_DAYS:
        cache.set(pending_admin_renewal_input_key(bot_id, chat_id), ("days", message_id), INPUT_TTL)
        return _render_admin_renewal_prompt(
            title="📅 تنظیم تعداد روز یادآوری پیش از انقضا",
            prompt=f"عددی بین ۱ تا {_number(MAX_RENEWAL_DAYS_BEFORE)} روز وارد کنید (مثلاً 3 برای سه روز قبل از پایان اشتراک):",
        )

    if data == ADMIN_REN_ASK_DISC:
        cache.set(pending_admin_renewal_input_key(bot_id, chat_id), ("disc", message_id), INPUT_TTL)
        return _render_admin_renewal_prompt(
            title="🎁 تنظیم درصد تخفیف تشویقی تمدید سریع",
            prompt="عددی بین ۰ تا ۱۰۰ وارد کنید (۰ یعنی بدون تخفیف تشویقی اضافه):",
        )

    if data == ADMIN_REN_RUN_NOW:
        clear_pending_admin_renewal_input(bot_id, chat_id)
        cfg = get_storefront_config()
        if not cfg.renewal_reminders_enabled:
            return render_admin_renewals_hub(
                notice="⚠️ ابتدا گزینهٔ «ارسال خودکار یادآور انقضا» را روشن کنید تا یادآورها صف‌گذاری شوند."
            )
        res = enqueue_due_subscription_renewal_reminders()
        total_new = res["soon_enqueued"] + res["expired_enqueued"]
        return render_admin_renewals_hub(
            notice=(
                f"✅ بررسی انجام شد: {_number(total_new)} پیام یادآوری جدید در صف ارسال قرار گرفت "
                f"(پیش از انقضا: {_number(res['soon_enqueued'])} · پایان اعتبار: {_number(res['expired_enqueued'])})."
            )
        )

    return render_admin_renewals_hub()


def apply_typed_admin_renewal_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    try:
        mode = pending_state[0]
        cleaned = (raw_text or "").translate(_DIGIT_MAP).replace("%", "").replace("٪", "").strip()
        if mode == "days":
            if not re.fullmatch(r"[0-9]{1,2}", cleaned):
                return _render_admin_renewal_prompt(
                    title="📅 تنظیم تعداد روز یادآوری پیش از انقضا",
                    prompt=f"لطفاً عددی صحیح بین ۱ تا {_number(MAX_RENEWAL_DAYS_BEFORE)} وارد کنید:",
                    error_notice="مقدار واردشده عدد معتبری نیست.",
                )
            try:
                updated = update_storefront_renewal_numbers(days_before=int(cleaned))
            except ValidationError as exc:
                return _render_admin_renewal_prompt(
                    title="📅 تنظیم تعداد روز یادآوری پیش از انقضا",
                    prompt="مقدار معتبر وارد کنید:",
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_renewal_input(bot_id, chat_id)
            return render_admin_renewals_hub(
                notice=f"✅ زمان ارسال یادآور به {_number(updated.renewal_days_before)} روز پیش از انقضا تغییر یافت."
            )

        if mode == "disc":
            if not re.fullmatch(r"[0-9]{1,3}", cleaned):
                return _render_admin_renewal_prompt(
                    title="🎁 تنظیم درصد تخفیف تشویقی تمدید سریع",
                    prompt="لطفاً عددی صحیح بین ۰ تا ۱۰۰ وارد کنید:",
                    error_notice="درصد واردشده معتبر نیست.",
                )
            try:
                updated = update_storefront_renewal_numbers(discount_percent=int(cleaned))
            except ValidationError as exc:
                return _render_admin_renewal_prompt(
                    title="🎁 تنظیم درصد تخفیف تشویقی تمدید سریع",
                    prompt="درصد معتبر بین ۰ تا ۱۰۰ وارد کنید:",
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_renewal_input(bot_id, chat_id)
            return render_admin_renewals_hub(
                notice=f"✅ تخفیف تشویقی تمدید سریع روی {_number(updated.renewal_discount_percent)}٪ تنظیم شد."
            )

        clear_pending_admin_renewal_input(bot_id, chat_id)
        return render_admin_renewals_hub()
    finally:
        connections.close_all()
