"""In-bot Telegram admin controls and group binding (/bind_alerts) for automated store alerts."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError

from orders.alerts import (
    bind_alert_target_chat,
    enqueue_test_group_alert,
    get_alert_runtime_config,
    set_alert_target_chat_from_input,
    set_low_stock_threshold,
    toggle_alert_flag,
)
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


ALERTS_PREFIX = "catalog:adm:al:"
OPEN_ALERTS = ALERTS_PREFIX + "open"
TOGGLE_ALERT_PREFIX = ALERTS_PREFIX + "tg:"
ASK_THRESHOLD = ALERTS_PREFIX + "thr"
ASK_CHAT_ID = ALERTS_PREFIX + "cid"
SEND_TEST = ALERTS_PREFIX + "test"

INPUT_TTL = 3600

_ALERT_TOGGLE_MAP = {
    "enabled": ("enabled", "سیستم اعلان خودکار"),
    "purchase": ("notify_successful_purchase", "اعلان خرید موفق"),
    "topup": ("notify_wallet_topup", "اعلان شارژ کیف‌پول"),
    "low_stock": ("notify_low_stock", "اعلان موجودی اندک"),
}


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-alert:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def render_admin_alerts_panel(*, notice: str = "") -> CatalogMenu:
    cfg = get_alert_runtime_config()
    title = "🔔 تنظیمات اعلان خودکار گروه تلگرام"

    master_txt = "🟢 روشن (فعال)" if cfg.enabled else "🔴 خاموش (غیرفعال)"
    if cfg.target_chat_id:
        title_part = f" ({cfg.target_chat_title})" if cfg.target_chat_title else ""
        dest_txt = f"{cfg.target_chat_id}{title_part}"
    else:
        dest_txt = "⚪ هنوز گروهی ثبت نشده است"

    summary = (
        f"وضعیت کلی · {master_txt}\n"
        f"گروه مقصد · {dest_txt}\n\n"
        f"• اعلان خرید موفق · {'🟢 فعال' if cfg.notify_successful_purchase else '🔴 غیرفعال'}\n"
        f"• اعلان شارژ کیف‌پول · {'🟢 فعال' if cfg.notify_wallet_topup else '🔴 غیرفعال'}\n"
        f"• اعلان موجودی اندک · {'🟢 فعال' if cfg.notify_low_stock else '🔴 غیرفعال'}\n"
        f"• عدد آستانهٔ موجودی اندک · {_number(cfg.low_stock_threshold)} عدد یا کمتر"
    )
    guide = (
        "💡 راهنمای اتصال گروه: ربات را عضو گروه تلگرام مورد نظر کنید و دستور /bind_alerts را داخل همان گروه بفرستید "
        "(یا با دکمهٔ زیر شناسهٔ عددی گروه را وارد نمایید)."
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 کلید اصلی اعلان‌ها: روشن (لمس برای خاموش‌کردن)"
                    if cfg.enabled
                    else "🔴 کلید اصلی اعلان‌ها: خاموش (لمس برای روشن‌کردن)"
                ),
                callback_data=f"{TOGGLE_ALERT_PREFIX}enabled",
            )
        ],
        [
            InlineKeyboardButton(
                text=("🟢 اعلان خرید موفق" if cfg.notify_successful_purchase else "🔴 اعلان خرید موفق"),
                callback_data=f"{TOGGLE_ALERT_PREFIX}purchase",
            ),
            InlineKeyboardButton(
                text=("🟢 اعلان شارژ کیف‌پول" if cfg.notify_wallet_topup else "🔴 اعلان شارژ کیف‌پول"),
                callback_data=f"{TOGGLE_ALERT_PREFIX}topup",
            ),
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"🟢 موجودی اندک (≤ {_number(cfg.low_stock_threshold)})"
                    if cfg.notify_low_stock
                    else f"🔴 موجودی اندک (≤ {_number(cfg.low_stock_threshold)})"
                ),
                callback_data=f"{TOGGLE_ALERT_PREFIX}low_stock",
            ),
            InlineKeyboardButton(
                text=f"🔢 تغییر عدد آستانه ({_number(cfg.low_stock_threshold)})",
                callback_data=ASK_THRESHOLD,
            ),
        ],
        [
            InlineKeyboardButton(text="📍 ثبت/تغییر شناسهٔ گروه", callback_data=ASK_CHAT_ID),
            InlineKeyboardButton(text="🧪 ارسال پیام تست", callback_data=SEND_TEST),
        ],
        [InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, summary, guide), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_prompt(*, title: str, prompt: str, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_ALERTS), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_alerts_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_ALERTS:
        clear_pending_input(bot_id, chat_id)
        return render_admin_alerts_panel()

    if data.startswith(TOGGLE_ALERT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        key = data[len(TOGGLE_ALERT_PREFIX):]
        target = _ALERT_TOGGLE_MAP.get(key)
        if target is None:
            return render_admin_alerts_panel()
        field_name, label = target
        updated = toggle_alert_flag(field_name)
        state_word = "فعال شد 🟢" if getattr(updated, field_name) else "غیرفعال شد 🔴"
        return render_admin_alerts_panel(notice=f"✅ {label} {state_word}")

    if data == ASK_THRESHOLD:
        cfg = get_alert_runtime_config()
        cache.set(pending_input_key(bot_id, chat_id), ("threshold", message_id), INPUT_TTL)
        return _render_prompt(
            title="🔢 تعیین عدد دقیق موجودی اندک",
            prompt=(
                f"عدد آستانهٔ فعلی · {_number(cfg.low_stock_threshold)} عدد\n\n"
                f"عدد دقیق مورد نظر خود (بین ۰ تا ۱۰٬۰۰۰) را بنویسید؛ هرگاه موجودی آزاد یک پلن پس از فروش به این عدد یا کمتر برسد، "
                f"پیام هشدار در گروه منتشر می‌شود:"
            ),
        )

    if data == ASK_CHAT_ID:
        cache.set(pending_input_key(bot_id, chat_id), ("chat_id", message_id), INPUT_TTL)
        return _render_prompt(
            title="📍 ثبت شناسهٔ عددی گروه تلگرام (Chat ID)",
            prompt=(
                "شناسهٔ عددی گروه یا کانال (مثلاً -1001234567890) را در همین گفت‌وگو بفرستید.\n\n"
                "💡 روش راحت‌تر: ربات را عضو گروه کنید و داخل گروه دستور /bind_alerts را بفرستید!"
            ),
        )

    if data == SEND_TEST:
        clear_pending_input(bot_id, chat_id)
        try:
            ev = enqueue_test_group_alert()
            return render_admin_alerts_panel(
                notice=f"✅ پیام آزمایشی برای گروه ({ev.chat_id}) ثبت و ارسال شد."
            )
        except ValidationError as exc:
            return render_admin_alerts_panel(notice=f"⚠️ {' '.join(exc.messages)}")

    return render_admin_alerts_panel()


def apply_typed_admin_alert_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id = pending_state

    if mode == "threshold":
        try:
            updated = set_low_stock_threshold(raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="🔢 تعیین عدد دقیق موجودی اندک",
                prompt="عدد صحیح معتبری بین ۰ تا ۱۰٬۰۰۰ وارد کنید:",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        return render_admin_alerts_panel(
            notice=f"✅ حد آستانهٔ موجودی اندک روی {_number(updated.low_stock_threshold)} عدد تنظیم شد."
        )

    if mode == "chat_id":
        try:
            updated = set_alert_target_chat_from_input(raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="📍 ثبت شناسهٔ عددی گروه تلگرام",
                prompt="شناسهٔ عددی معتبر گروه (مانند -1001234567890) را ارسال کنید:",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        return render_admin_alerts_panel(
            notice=f"✅ شناسهٔ گروه مقصد روی {updated.target_chat_id} ذخیره شد."
        )

    clear_pending_input(bot_id, chat_id)
    return render_admin_alerts_panel()


def bind_group_from_command_sync(*, chat_id: int, chat_title: str) -> str:
    updated = bind_alert_target_chat(chat_id=chat_id, chat_title=chat_title, enable=True)
    title_line = f"عنوان گروه · {updated.target_chat_title}\n" if updated.target_chat_title else ""
    return (
        f"✅ این گروه برای دریافت اعلان‌های خودکار فروشگاه ثبت و فعال شد!\n"
        f"{title_line}"
        f"شناسهٔ گروه · {updated.target_chat_id}\n"
        f"حد آستانهٔ موجودی اندک · {_number(updated.low_stock_threshold)} عدد\n\n"
        f"از این لحظه اعلان‌های خرید موفق، شارژ کیف‌پول و هشدار موجودی اندک در همین گروه منتشر می‌شوند."
    )
