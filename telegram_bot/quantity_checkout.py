"""Interactive quantity selector (preset buttons like 1, 3, 5, 10 + typed custom quantity) on Telegram plan summaries."""

from __future__ import annotations

from dataclasses import replace
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, User
from django.core.cache import cache
from django.core.signing import b62_decode, b62_encode

from catalog import selectors
from catalog.models import TOMAN_UNIT
from .catalog import (
    CatalogMenu,
    HOME,
    HOME_LABEL,
    MAX_OBJECT_ID,
    PlanSelection,
    _button,
    _message,
    _number,
    _text_length,
    render_menu,
    render_zibal_notice,
)


PREFIX = "catalog:q:"
SET_PREFIX = PREFIX + "s:"
ASK_PREFIX = PREFIX + "a:"
PRIVATE_NOTICE = "انتخاب تعداد خرید فقط در گفت‌وگوی خصوصی خودتان با ربات مجاز است."
STALE_NOTICE = "این فرم انتخاب تعداد منقضی شده است. پلن مورد نظر را دوباره از ویترین باز کنید."
QTY_TTL = 3600

_SET_RE = re.compile(r"([0-9A-Za-z]{1,11})\.([0-9A-Za-z]{1,6})")
_DIGIT_NORM = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-qty:input:{bot_id}:{chat_id}"


def selected_qty_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-qty:sel:{bot_id}:{telegram_id}:{message_id}"


def summary_back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-qty:back:{bot_id}:{telegram_id}:{message_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def clear_selected_quantity(bot_id: int, telegram_id: int, message_id: int) -> None:
    cache.delete(selected_qty_key(bot_id, telegram_id, message_id))


def peek_selected_quantity(bot_id: int, telegram_id: int, message_id: int, plan_id: int) -> int:
    saved = cache.get(selected_qty_key(bot_id, telegram_id, message_id))
    if not isinstance(saved, tuple) or len(saved) != 2 or saved[0] != plan_id:
        return 1
    val = saved[1]
    if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
        return val
    return 1


def effective_max_quantity_for_selection(
    selection: PlanSelection,
    cfg: selectors.StorefrontConfig | None = None,
) -> int:
    if not selection.is_purchasable:
        return 1
    runtime = selectors.get_storefront_config() if cfg is None else cfg
    if not runtime.bulk_purchase_enabled:
        return 1
    cap = max(1, int(runtime.bulk_max_quantity))
    if selection.manual_fulfillment or selection.supplier_fulfillment:
        return cap
    return max(1, min(cap, int(selection.available_count)))


def effective_max_quantity_for_plan(plan, cfg: selectors.StorefrontConfig | None = None) -> int:
    runtime = selectors.get_storefront_config() if cfg is None else cfg
    if not runtime.bulk_purchase_enabled:
        return 1
    cap = max(1, int(runtime.bulk_max_quantity))
    if plan.is_on_demand_fulfillment:
        return cap
    avail = int(getattr(plan, "available_count", 0) or 0)
    return max(1, min(cap, avail))


def _parse_set_callback(data: str) -> tuple[int, int] | None:
    if not data.startswith(SET_PREFIX):
        return None
    m = _SET_RE.fullmatch(data[len(SET_PREFIX):])
    if not m:
        return None
    plan_id = b62_decode(m[1])
    qty = b62_decode(m[2])
    if 0 < plan_id <= MAX_OBJECT_ID and 1 <= qty <= 500:
        return plan_id, qty
    return None


def _parse_ask_callback(data: str) -> int | None:
    if not data.startswith(ASK_PREFIX):
        return None
    token = data[len(ASK_PREFIX):]
    if not token or len(token) > 11 or not token.isalnum():
        return None
    plan_id = b62_decode(token)
    return plan_id if 0 < plan_id <= MAX_OBJECT_ID else None


def quantity_input_prompt(
    max_allowed: int,
    cancel_callback: str,
    *,
    is_stock_limited: bool = False,
    current_qty: int = 1,
    error_message: str = "",
) -> CatalogMenu:
    title = "🔢 ثبت تعداد دلخواه خرید"
    limit_note = (
        f"موجودی قابل خرید فعلی · حداکثر {_number(max_allowed)} عدد"
        if is_stock_limited
        else f"حداکثر تعداد قابل ثبت در یک سفارش · {_number(max_allowed)} عدد"
    )
    sections = []
    if error_message:
        sections.append(f"❌ {error_message}")
    sections.append(
        f"تعداد انتخاب‌شدهٔ فعلی · {_number(current_qty)} عدد\n"
        f"{limit_note}\n\n"
        f"عدد صحیح مورد نظر خود (بین ۱ تا {_number(max_allowed)}) را در همین گفت‌وگو تایپ و ارسال کنید.\n"
        "💡 در صورت انتخاب بیش از ۱ عدد، تمام کدها/لایسنس‌ها پس از یک پرداخت واحد، یک‌جا در قالب فایل txt برایتان ارسال می‌شوند."
    )
    rows = [[_button("↩️ انصراف و بازگشت", cancel_callback), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def decorate_summary_with_quantity(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    flash_notice: str = "",
) -> tuple[CatalogMenu, int]:
    """Attach preset quantity buttons + custom quantity button and return (decorated_menu, selected_quantity)."""
    selection = menu.selection
    if selection is None or not selection.is_purchasable:
        return menu, 1
    if selection.quoted_price is not None and selection.price != selection.quoted_price:
        return menu, 1

    cfg = selectors.get_storefront_config()
    cache.set(summary_back_key(bot_id, user.id, message_id), summary_callback, QTY_TTL)
    eff_max = effective_max_quantity_for_selection(selection, cfg)
    qty = peek_selected_quantity(bot_id, user.id, message_id, selection.plan_id)

    clamp_notice = ""
    if qty > eff_max:
        qty = eff_max
        if qty <= 1:
            clear_selected_quantity(bot_id, user.id, message_id)
        else:
            cache.set(selected_qty_key(bot_id, user.id, message_id), (selection.plan_id, qty), QTY_TTL)
        clamp_notice = f"ℹ️ با توجه به ظرفیت فعلی، تعداد انتخابی به {_number(qty)} عدد تنظیم شد."

    extra_sections = [item for item in (flash_notice, clamp_notice) if item]
    if qty > 1:
        gross_total = selection.price * qty
        extra_sections.append(
            f"🔢 تعداد انتخابی · {_number(qty)} عدد (تحویل یک‌جا در فایل txt)\n"
            f"💰 جمع قیمت پایه ({_number(qty)} × {_number(selection.price)}) · {_number(gross_total)} {TOMAN_UNIT}"
        )

    qty_rows: list[list[InlineKeyboardButton]] = []
    if cfg.bulk_purchase_enabled and eff_max > 1:
        visible_presets = [p for p in cfg.bulk_preset_quantities if 1 <= p <= eff_max]
        if len(visible_presets) > 1 or cfg.bulk_custom_quantity_enabled:
            for start_idx in range(0, len(visible_presets), 4):
                chunk = visible_presets[start_idx: start_idx + 4]
                qty_rows.append([
                    InlineKeyboardButton(
                        text=(f"✅ {_number(p)} عدد" if p == qty else f"{_number(p)} عدد"),
                        callback_data=f"{SET_PREFIX}{b62_encode(selection.plan_id)}.{b62_encode(p)}",
                    )
                    for p in chunk
                ])
            if cfg.bulk_custom_quantity_enabled:
                custom_lbl = (
                    f"✅ تعداد دلخواه: {_number(qty)} عدد (ویرایش ✏️)"
                    if qty not in visible_presets
                    else "✏️ ثبت تعداد دلخواه"
                )
                qty_rows.append([
                    InlineKeyboardButton(
                        text=custom_lbl,
                        callback_data=f"{ASK_PREFIX}{b62_encode(selection.plan_id)}",
                    )
                ])

    rows = [*qty_rows, *menu.markup.inline_keyboard]
    updated_text = _message(menu.text, *extra_sections) if extra_sections else menu.text
    return replace(menu, text=updated_text, markup=InlineKeyboardMarkup(inline_keyboard=rows)), qty


def handle_quantity_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, str | None, str]:
    """Return (menu, summary_callback_to_redecorate_or_None, flash_notice)."""
    saved_back = cache.get(summary_back_key(bot_id, user.id, message_id))

    if data.startswith(SET_PREFIX):
        parsed = _parse_set_callback(data)
        if parsed is None:
            return render_zibal_notice(STALE_NOTICE, HOME), None, ""
        plan_id, requested_qty = parsed
        summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
        if plan is None or not (plan.is_on_demand_fulfillment or plan.available_count > 0):
            return render_zibal_notice("این پلن در حال حاضر موجود یا فعال نیست.", summary_cb), None, ""

        cfg = selectors.get_storefront_config()
        eff_max = effective_max_quantity_for_plan(plan, cfg)
        chosen = min(requested_qty, eff_max)
        clear_pending_input(bot_id, chat_id)
        if chosen <= 1:
            clear_selected_quantity(bot_id, user.id, message_id)
        else:
            cache.set(selected_qty_key(bot_id, user.id, message_id), (plan_id, chosen), QTY_TTL)
        notice = (
            f"ℹ️ موجودی فعلی {_number(eff_max)} عدد است؛ تعداد روی {_number(chosen)} عدد تنظیم شد."
            if chosen < requested_qty
            else ""
        )
        return render_menu(summary_cb), summary_cb, notice

    if data.startswith(ASK_PREFIX):
        plan_id = _parse_ask_callback(data)
        if plan_id is None:
            return render_zibal_notice(STALE_NOTICE, HOME), None, ""
        summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
        plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
        if plan is None or not (plan.is_on_demand_fulfillment or plan.available_count > 0):
            return render_zibal_notice("این پلن در حال حاضر موجود یا فعال نیست.", summary_cb), None, ""

        cfg = selectors.get_storefront_config()
        if not cfg.bulk_purchase_enabled or not cfg.bulk_custom_quantity_enabled:
            return render_menu(summary_cb), summary_cb, "ثبت تعداد دلخواه در حال حاضر غیرفعال است."

        eff_max = effective_max_quantity_for_plan(plan, cfg)
        if eff_max <= 1:
            return render_menu(summary_cb), summary_cb, "در حال حاضر فقط ۱ عدد از این پلن قابل خرید است."

        cur_qty = peek_selected_quantity(bot_id, user.id, message_id, plan.pk)
        cache.set(pending_input_key(bot_id, chat_id), (message_id, plan.pk, summary_cb), QTY_TTL)
        return (
            quantity_input_prompt(
                eff_max,
                summary_cb,
                is_stock_limited=not plan.is_on_demand_fulfillment,
                current_qty=cur_qty,
            ),
            None,
            "",
        )

    return render_zibal_notice(STALE_NOTICE, HOME), None, ""


def apply_typed_quantity(
    raw_text: str,
    *,
    user: User,
    bot_id: int,
    chat_id: int,
    target_message_id: int,
    plan_id: int,
    summary_callback: str,
) -> tuple[CatalogMenu, str | None, str]:
    """Validate typed custom quantity; return (menu, summary_cb_if_applied, flash_notice)."""
    plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
    if plan is None or not (plan.is_on_demand_fulfillment or plan.available_count > 0):
        clear_pending_input(bot_id, chat_id)
        return render_zibal_notice("این پلن دیگر در دسترس یا دارای موجودی نیست.", HOME), None, ""

    cfg = selectors.get_storefront_config()
    if not cfg.bulk_purchase_enabled or not cfg.bulk_custom_quantity_enabled:
        clear_pending_input(bot_id, chat_id)
        return render_menu(summary_callback), summary_callback, "ثبت تعداد دلخواه غیرفعال شده است."

    eff_max = effective_max_quantity_for_plan(plan, cfg)
    cur_qty = peek_selected_quantity(bot_id, user.id, target_message_id, plan.pk)
    cleaned = (raw_text or "").translate(_DIGIT_NORM).replace(",", "").replace("٬", "").strip()

    if not cleaned or not cleaned.isascii() or not cleaned.isdecimal():
        return (
            quantity_input_prompt(
                eff_max,
                summary_callback,
                is_stock_limited=not plan.is_on_demand_fulfillment,
                current_qty=cur_qty,
                error_message=f"لطفاً فقط یک عدد صحیح بین ۱ تا {_number(eff_max)} وارد کنید.",
            ),
            None,
            "",
        )

    val = int(cleaned)
    if val < 1:
        return (
            quantity_input_prompt(
                eff_max,
                summary_callback,
                is_stock_limited=not plan.is_on_demand_fulfillment,
                current_qty=cur_qty,
                error_message="تعداد خرید باید حداقل ۱ عدد باشد.",
            ),
            None,
            "",
        )
    if val > eff_max:
        err = (
            f"موجودی آزاد فعلی این پلن {_number(eff_max)} عدد است؛ عددی بین ۱ تا {_number(eff_max)} وارد کنید."
            if not plan.is_on_demand_fulfillment
            else f"حداکثر تعداد مجاز در یک سفارش {_number(eff_max)} عدد است."
        )
        return (
            quantity_input_prompt(
                eff_max,
                summary_callback,
                is_stock_limited=not plan.is_on_demand_fulfillment,
                current_qty=cur_qty,
                error_message=err,
            ),
            None,
            "",
        )

    clear_pending_input(bot_id, chat_id)
    if val == 1:
        clear_selected_quantity(bot_id, user.id, target_message_id)
    else:
        cache.set(selected_qty_key(bot_id, user.id, target_message_id), (plan_id, val), QTY_TTL)
    return render_menu(summary_callback), summary_callback, f"✅ تعداد خرید روی {_number(val)} عدد تنظیم شد."
