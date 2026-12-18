"""In-bot Telegram admin panel (/admin & /panel) for toggling Zibal, Zarinpal, and Stars live."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.conf import settings

from catalog.selectors import get_storefront_config
from orders.gateways import (
    get_gateway_runtime_config,
    is_zarinpal_ready,
    is_zibal_ready,
    toggle_gateway_flag,
    toman_routing_status_label,
)
from orders.models import Customer, PaymentGatewaySettings
from orders.wallet_topups import toggle_store_credit_flag
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


PREFIX = "catalog:adm:"
OPEN_PANEL = PREFIX + "open"
TOGGLE_PREFIX = PREFIX + "toggle:"
DENIED_NOTICE = "شما مجوز دسترسی به پنل مدیریت ربات را ندارید."

_TOGGLE_MAP = {
    "zibal": ("zibal_enabled", "درگاه زیبال"),
    "zarinpal": ("zarinpal_enabled", "درگاه زرین‌پال"),
    "stars": ("stars_enabled", "پرداخت استارز (Stars)"),
}


def is_authorized_bot_admin(telegram_id: int | None, *, customer: Customer | None = None) -> bool:
    if type(telegram_id) is not int or telegram_id <= 0:
        return False
    if telegram_id in settings.BOT_ADMIN_IDS:
        return True
    if customer is not None and customer.telegram_id == telegram_id:
        return bool(customer.is_bot_admin)
    return Customer.objects.filter(telegram_id=telegram_id, is_bot_admin=True).exists()


def _mode_label(mode: str) -> str:
    return "واقعی" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "آزمایشی"


def render_bot_admin_panel(*, notice: str = "") -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    title = "⚙️ پنل مدیریت درگاه‌های پرداخت"

    zibal_state = "🟢 فعال" if cfg.zibal_enabled else "🔴 غیرفعال"
    zibal_ready = "" if is_zibal_ready(cfg) else " ⚠️ (نیازمند تنظیم مرچنت/کالبک)"
    zarinpal_state = "🟢 فعال" if cfg.zarinpal_enabled else "🔴 غیرفعال"
    zarinpal_ready = "" if is_zarinpal_ready(cfg) else " ⚠️ (نیازمند تنظیم مرچنت/کالبک)"
    stars_state = "🟢 فعال" if cfg.stars_enabled else "🔴 غیرفعال"
    stars_rate = (
        f" (نرخ هر استارز: {_number(cfg.toman_per_star)} تومان)"
        if cfg.toman_per_star
        else " (فقط پلن‌های دارای قیمت اختصاصی استارز)"
    )
    wallet_enabled = get_storefront_config().store_credit_enabled
    wallet_state = "🟢 فعال" if wallet_enabled else "🔴 غیرفعال"

    summary = (
        f"وضعیت درگاه تومانی · {toman_routing_status_label(cfg)}\n\n"
        f"• زیبال ({_mode_label(cfg.zibal_mode)}) · {zibal_state}{zibal_ready}\n"
        f"• زرین‌پال ({_mode_label(cfg.zarinpal_mode)}) · {zarinpal_state}{zarinpal_ready}\n"
        f"• تلگرام استارز · {stars_state}{stars_rate}\n"
        f"• کیف‌پول فروشگاه · {wallet_state}"
    )
    hint = "با لمس هر دکمه، وضعیت فعال یا غیرفعال بودن آن گزینه بلافاصله در دیتابیس تغییر می‌کند."
    text = _message(title, notice, summary, hint)

    rows = [
        [
            InlineKeyboardButton(
                text=("🟢 درگاه زیبال: فعال (لمس برای غیرفعال‌سازی)" if cfg.zibal_enabled
                      else "🔴 درگاه زیبال: غیرفعال (لمس برای فعال‌سازی)"),
                callback_data=f"{TOGGLE_PREFIX}zibal",
            )
        ],
        [
            InlineKeyboardButton(
                text=("🟢 درگاه زرین‌پال: فعال (لمس برای غیرفعال‌سازی)" if cfg.zarinpal_enabled
                      else "🔴 درگاه زرین‌پال: غیرفعال (لمس برای فعال‌سازی)"),
                callback_data=f"{TOGGLE_PREFIX}zarinpal",
            )
        ],
        [
            InlineKeyboardButton(
                text=("🟢 پرداخت استارز: فعال (لمس برای غیرفعال‌سازی)" if cfg.stars_enabled
                      else "🔴 پرداخت استارز: غیرفعال (لمس برای فعال‌سازی)"),
                callback_data=f"{TOGGLE_PREFIX}stars",
            )
        ],
        [
            InlineKeyboardButton(
                text=("🟢 کیف‌پول فروشگاه: فعال (لمس برای غیرفعال‌سازی)" if wallet_enabled
                      else "🔴 کیف‌پول فروشگاه: غیرفعال (لمس برای فعال‌سازی)"),
                callback_data=f"{TOGGLE_PREFIX}wallet",
            )
        ],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_bot_admin_callback(data: str, *, telegram_id: int) -> CatalogMenu | None:
    if not is_authorized_bot_admin(telegram_id):
        return None
    if data == OPEN_PANEL:
        return render_bot_admin_panel()
    if data.startswith(TOGGLE_PREFIX):
        key = data[len(TOGGLE_PREFIX):]
        if key == "wallet":
            updated_storefront = toggle_store_credit_flag()
            state_word = "فعال شد 🟢" if updated_storefront.store_credit_enabled else "غیرفعال شد 🔴"
            return render_bot_admin_panel(notice=f"✅ کیف‌پول فروشگاه {state_word}")
        target = _TOGGLE_MAP.get(key)
        if target is None:
            return render_bot_admin_panel()
        field_name, label = target
        updated = toggle_gateway_flag(field_name)
        now_enabled = getattr(updated, field_name)
        state_word = "فعال شد 🟢" if now_enabled else "غیرفعال شد 🔴"
        return render_bot_admin_panel(notice=f"✅ {label} {state_word}")
    return render_bot_admin_panel()
