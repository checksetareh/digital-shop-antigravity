"""In-bot Telegram admin panel (/bulk & /admin) for managing preset bulk quantities, custom quantity input, and max order cap."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction

from catalog.models import (
    MAX_BULK_ORDER_LIMIT,
    StorefrontSettings,
    format_bulk_preset_quantities,
    parse_bulk_preset_quantities,
)
from catalog.selectors import get_storefront_config
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


BULK_ADMIN_PREFIX = "catalog:adm:blk:"
OPEN_BULK_ADMIN = BULK_ADMIN_PREFIX + "hub"
TOGGLE_BULK_ENABLED = BULK_ADMIN_PREFIX + "tgl:en"
TOGGLE_BULK_CUSTOM = BULK_ADMIN_PREFIX + "tgl:cu"
ASK_BULK_PRESETS = BULK_ADMIN_PREFIX + "edt:pr"
ASK_BULK_MAX = BULK_ADMIN_PREFIX + "edt:mx"

ADMIN_PANEL_CALLBACK = "catalog:adm:open"
INPUT_TTL = 1800
_DIGIT_NORM = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-bulk:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def _get_or_create_storefront_settings_for_update() -> StorefrontSettings:
    existing = StorefrontSettings.objects.select_for_update().filter(pk=1).first()
    if existing is not None:
        return existing
    return StorefrontSettings.objects.create(
        pk=1,
        store_name=settings.BOT_STORE_NAME,
        website_url=settings.BOT_WEBSITE_URL,
        support_url=settings.BOT_SUPPORT_URL,
        store_credit_enabled=settings.STORE_CREDIT_ENABLED,
        support_tickets_enabled=settings.SUPPORT_TICKETS_ENABLED,
        forced_join_enabled=settings.FORCED_JOIN_ENABLED,
    )


def render_admin_bulk_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    title = "📦 تنظیمات خرید تعدادی در یک سفارش (Bulk Quantity)"
    presets_txt = "، ".join(_number(p) for p in cfg.bulk_preset_quantities)

    body = "\n".join([
        f"• وضعیت خرید تعدادی · {'🟢 فعال' if cfg.bulk_purchase_enabled else '🔴 غیرفعال'}",
        f"• دکمه‌های ثابت انتخاب تعداد · {presets_txt} عدد",
        f"• امکان تایپ عدد دلخواه توسط مشتری · {'🟢 فعال' if cfg.bulk_custom_quantity_enabled else '🔴 غیرفعال'}",
        f"• حداکثر تعداد مجاز در هر سفارش · {_number(cfg.bulk_max_quantity)} عدد",
        "• نحوهٔ تحویل بیش از ۱ عدد · ارسال خودکار یک‌جا در فایل txt",
    ])
    hint = "هر تغییری در این بخش بلافاصله روی ویترین ربات و پنل وب اعمال می‌شود."

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 خرید تعدادی: فعال (لمس برای غیرفعال‌سازی)"
                    if cfg.bulk_purchase_enabled
                    else "🔴 خرید تعدادی: غیرفعال (لمس برای فعال‌سازی)"
                ),
                callback_data=TOGGLE_BULK_ENABLED,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟢 تایپ تعداد دلخواه مشتری: فعال"
                    if cfg.bulk_custom_quantity_enabled
                    else "🔴 تایپ تعداد دلخواه مشتری: غیرفعال"
                ),
                callback_data=TOGGLE_BULK_CUSTOM,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"✏️ ویرایش اعداد ثابت ({presets_txt})",
                callback_data=ASK_BULK_PRESETS,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"✏️ ویرایش سقف تعداد سفارش ({_number(cfg.bulk_max_quantity)} عدد)",
                callback_data=ASK_BULK_MAX,
            )
        ],
        [_button("↩️ پنل مدیریت", ADMIN_PANEL_CALLBACK), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body, hint), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_presets_prompt(*, error_message: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    cur = ", ".join(str(p) for p in cfg.bulk_preset_quantities)
    title = "✏️ ویرایش اعداد ثابت انتخاب تعداد"
    body = (
        f"اعداد فعلی · {cur}\n"
        f"سقف مجاز فعلی هر سفارش · {_number(cfg.bulk_max_quantity)} عدد\n\n"
        "اعداد پیشنهادی مورد نظر خود را با کاما یا فاصله در یک خط بفرستید (حداکثر ۸ عدد؛ عدد ۱ همیشه خودکار لحاظ می‌شود).\n"
        "مثال:\n"
        "1, 3, 5, 10"
    )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", OPEN_BULK_ADMIN), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_max_prompt(*, error_message: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    title = "✏️ ویرایش حداکثر تعداد مجاز در یک سفارش"
    body = (
        f"سقف فعلی · {_number(cfg.bulk_max_quantity)} عدد\n\n"
        f"حداکثر تعداد قابل خرید در یک تراکنش واحد (عددی بین ۱ تا {_number(MAX_BULK_ORDER_LIMIT)}) را ارسال کنید.\n"
        "مثال: 100"
    )
    err = f"❌ {error_message}" if error_message else ""
    rows = [[_button("↩️ انصراف", OPEN_BULK_ADMIN), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, err, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_bulk_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_BULK_ADMIN:
        clear_pending_input(bot_id, chat_id)
        return render_admin_bulk_hub()

    if data == TOGGLE_BULK_ENABLED:
        clear_pending_input(bot_id, chat_id)
        with transaction.atomic():
            obj = _get_or_create_storefront_settings_for_update()
            obj.bulk_purchase_enabled = not obj.bulk_purchase_enabled
            obj.save(update_fields=["bulk_purchase_enabled", "updated_at"])
        word = "فعال شد 🟢" if obj.bulk_purchase_enabled else "غیرفعال شد 🔴"
        return render_admin_bulk_hub(notice=f"✅ خرید تعدادی در یک سفارش {word}")

    if data == TOGGLE_BULK_CUSTOM:
        clear_pending_input(bot_id, chat_id)
        with transaction.atomic():
            obj = _get_or_create_storefront_settings_for_update()
            obj.bulk_custom_quantity_enabled = not obj.bulk_custom_quantity_enabled
            obj.save(update_fields=["bulk_custom_quantity_enabled", "updated_at"])
        word = "فعال شد 🟢" if obj.bulk_custom_quantity_enabled else "غیرفعال شد 🔴"
        return render_admin_bulk_hub(notice=f"✅ امکان تایپ تعداد دلخواه توسط مشتری {word}")

    if data == ASK_BULK_PRESETS:
        cache.set(pending_input_key(bot_id, chat_id), ("presets", message_id), INPUT_TTL)
        return _render_presets_prompt()

    if data == ASK_BULK_MAX:
        cache.set(pending_input_key(bot_id, chat_id), ("max_qty", message_id), INPUT_TTL)
        return _render_max_prompt()

    return render_admin_bulk_hub()


def apply_typed_admin_bulk_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode = pending_state[0]
    cleaned = (raw_text or "").strip()

    if mode == "presets":
        try:
            with transaction.atomic():
                obj = _get_or_create_storefront_settings_for_update()
                parsed = parse_bulk_preset_quantities(
                    cleaned,
                    max_quantity=int(obj.bulk_max_quantity or 100),
                    strict=True,
                )
                obj.bulk_preset_quantities = format_bulk_preset_quantities(parsed)
                obj.save(update_fields=["bulk_preset_quantities", "updated_at"])
        except ValidationError as exc:
            return _render_presets_prompt(error_message=" ".join(exc.messages))
        clear_pending_input(bot_id, chat_id)
        disp = "، ".join(_number(p) for p in parsed)
        return render_admin_bulk_hub(notice=f"✅ اعداد ثابت انتخاب تعداد روی «{disp}» ذخیره شد.")

    if mode == "max_qty":
        norm = cleaned.translate(_DIGIT_NORM).replace(",", "").replace("٬", "").strip()
        if not norm or not norm.isascii() or not norm.isdecimal():
            return _render_max_prompt(error_message=f"لطفاً عددی صحیح بین ۱ تا {_number(MAX_BULK_ORDER_LIMIT)} وارد کنید.")
        val = int(norm)
        if not 1 <= val <= MAX_BULK_ORDER_LIMIT:
            return _render_max_prompt(error_message=f"سقف تعداد باید بین ۱ تا {_number(MAX_BULK_ORDER_LIMIT)} باشد.")
        with transaction.atomic():
            obj = _get_or_create_storefront_settings_for_update()
            obj.bulk_max_quantity = val
            clamped_presets = parse_bulk_preset_quantities(
                obj.bulk_preset_quantities,
                max_quantity=val,
                strict=False,
            )
            obj.bulk_preset_quantities = format_bulk_preset_quantities(clamped_presets)
            obj.save(update_fields=["bulk_max_quantity", "bulk_preset_quantities", "updated_at"])
        clear_pending_input(bot_id, chat_id)
        return render_admin_bulk_hub(notice=f"✅ سقف تعداد در هر سفارش روی {_number(val)} عدد تنظیم شد.")

    clear_pending_input(bot_id, chat_id)
    return render_admin_bulk_hub()
