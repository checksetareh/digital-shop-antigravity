"""Interactive pre-payment customer account details collection on Telegram plan summaries."""

from dataclasses import replace

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.signing import b62_decode, b62_encode

from catalog import selectors
from catalog.models import DEFAULT_CUSTOMER_INPUT_PROMPT
from .catalog import (
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    _button,
    _message,
    _shorten,
    _text_length,
    render_menu,
    render_zibal_notice,
)


PREFIX = "catalog:ci:"
ASK_PREFIX = PREFIX + "ask:"
PRIVATE_NOTICE = "ثبت مشخصات اکانت فقط در گفت‌وگوی خصوصی خودتان با ربات مجاز است."
STALE_NOTICE = "این فرم منقضی شده است. لطفاً پلن مورد نظر را دوباره از ویترین باز کنید."
INPUT_TTL = 3600


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-cust-input:pending:{bot_id}:{chat_id}"


def saved_input_key(bot_id: int, telegram_id: int, plan_id: int) -> str:
    return f"store-cust-input:saved:{bot_id}:{telegram_id}:{plan_id}"


def summary_back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-cust-input:back:{bot_id}:{telegram_id}:{message_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def get_saved_customer_input(bot_id: int, telegram_id: int, plan_id: int) -> str:
    val = cache.get(saved_input_key(bot_id, telegram_id, plan_id))
    return val if isinstance(val, str) else ""


def clear_saved_customer_input(bot_id: int, telegram_id: int, plan_id: int) -> None:
    cache.delete(saved_input_key(bot_id, telegram_id, plan_id))


def _parse_plan_id(data: str, prefix: str) -> int | None:
    if not data.startswith(prefix):
        return None
    token = data[len(prefix):]
    if not token or len(token) > 11 or not token.isalnum():
        return None
    plan_id = b62_decode(token)
    return plan_id if 0 < plan_id <= MAX_OBJECT_ID else None


def account_input_prompt(prompt_text: str, cancel_callback: str, *, current_value: str = "", error_message: str = "") -> CatalogMenu:
    title = "📝 ثبت مشخصات اکانت برای سفارش"
    ask_line = (prompt_text or "").strip() or DEFAULT_CUSTOMER_INPUT_PROMPT
    sections = []
    if error_message:
        sections.append(f"❌ {error_message}")
    if current_value:
        sections.append(f"مقدار فعلی ثبت‌شده:\n{current_value}")
    sections.append(f"لطفاً اطلاعات موردنیاز را با دقت در همین گفت‌وگو بنویسید و ارسال کنید:\n\n«{ask_line}»")
    rows = [[_button("↩️ انصراف و بازگشت", cancel_callback), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def decorate_summary_with_customer_input(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    flash_notice: str = "",
) -> tuple[CatalogMenu, bool]:
    """Attach customer account input CTA or saved value; return (menu, ready_for_payment)."""
    selection = menu.selection
    if selection is None or not selection.is_purchasable:
        return menu, False
    if selection.quoted_price is not None and selection.price != selection.quoted_price:
        return menu, False
    if not selection.requires_customer_input:
        if flash_notice:
            return replace(menu, text=_message(menu.text, flash_notice)), True
        return menu, True

    cache.set(summary_back_key(bot_id, user.id, message_id), summary_callback, INPUT_TTL)
    saved_value = get_saved_customer_input(bot_id, user.id, selection.plan_id)
    ask_cb = f"{ASK_PREFIX}{b62_encode(selection.plan_id)}"

    if not saved_value:
        cta_btn = InlineKeyboardButton(
            text="📝 ثبت مشخصات اکانت و ادامهٔ خرید",
            callback_data=ask_cb,
        )
        rows = [[cta_btn], *menu.markup.inline_keyboard]
        extra = [s for s in (flash_notice, "⚠️ برای نمایش دکمه‌های پرداخت، ابتدا مشخصات اکانت خود را ثبت کنید.") if s]
        return (
            replace(
                menu,
                text=_message(menu.text, *extra),
                markup=InlineKeyboardMarkup(inline_keyboard=rows),
            ),
            False,
        )

    edit_btn = InlineKeyboardButton(text="✏️ ویرایش مشخصات اکانت", callback_data=ask_cb)
    rows = [[edit_btn], *menu.markup.inline_keyboard]
    saved_box = f"✅ مشخصات اکانت ثبت‌شده برای این سفارش:\n{_shorten(saved_value, 450)}"
    extra = [s for s in (flash_notice, saved_box) if s]
    return (
        replace(
            menu,
            text=_message(menu.text, *extra),
            markup=InlineKeyboardMarkup(inline_keyboard=rows),
        ),
        True,
    )


def handle_customer_input_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    saved_back = cache.get(summary_back_key(bot_id, user.id, message_id))
    plan_id = _parse_plan_id(data, ASK_PREFIX)
    if plan_id is None:
        return render_zibal_notice(STALE_NOTICE, HOME)
    summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
    plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
    if plan is None or not (plan.is_on_demand_fulfillment or plan.available_count > 0):
        return render_zibal_notice("این پلن در حال حاضر در دسترس نیست.", summary_cb)
    if not plan.requires_customer_input:
        return render_menu(summary_cb)

    current_val = get_saved_customer_input(bot_id, user.id, plan.pk)
    cache.set(pending_input_key(bot_id, chat_id), (message_id, plan.pk, summary_cb), INPUT_TTL)
    return account_input_prompt(
        plan.effective_customer_input_prompt,
        summary_cb,
        current_value=current_val,
    )


def apply_typed_customer_input(
    raw_text: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    plan_id: int,
    summary_callback: str,
) -> tuple[CatalogMenu, str | None, str]:
    """Validate & save typed customer account info; return (menu, summary_cb_if_saved, flash_notice)."""
    plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
    if plan is None:
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("این پلن دیگر در دسترس نیست.", HOME), None, ""

    cleaned = (raw_text or "").strip()
    if not cleaned:
        return (
            account_input_prompt(
                plan.effective_customer_input_prompt,
                summary_callback,
                error_message="مشخصات اکانت نمی‌تواند خالی باشد.",
            ),
            None,
            "",
        )
    if len(cleaned) > 1500:
        return (
            account_input_prompt(
                plan.effective_customer_input_prompt,
                summary_callback,
                error_message="طول مشخصات واردشده حداکثر می‌تواند ۱٬۵۰۰ نویسه باشد.",
            ),
            None,
            "",
        )

    clear_pending_input(bot_id, chat_id)
    cache.set(saved_input_key(bot_id, user.id, plan_id), cleaned, INPUT_TTL)
    base_menu = render_menu(summary_callback)
    return base_menu, summary_callback, "✅ مشخصات اکانت شما ثبت شد؛ اکنون روش پرداخت را انتخاب کنید."
