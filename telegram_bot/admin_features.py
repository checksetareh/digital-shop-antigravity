"""Unified in-bot feature switchboard (/features, /ux) and backup & health hub (/backup)."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections

from catalog.selectors import get_storefront_config, toggle_storefront_flag
from orders.alerts import (
    get_alert_runtime_config,
    set_backup_interval_hours,
    set_backup_target_chat_from_input,
    toggle_alert_flag,
)
from orders.backups import build_shop_health_summary_text, resolve_backup_target_chat_id
from orders.gateways import get_gateway_runtime_config, toggle_gateway_flag
from . import admin_faq, admin_security, renewals_bot
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


FEAT_PREFIX = "catalog:adm:feat:"
OPEN_FEATURES_HUB = FEAT_PREFIX + "hub"
FEAT_TOGGLE_PREFIX = FEAT_PREFIX + "tg:"
FEAT_SYNC_COMMANDS = FEAT_PREFIX + "synccmd"

BACKUP_PREFIX = "catalog:adm:bak:"
OPEN_BACKUP_HUB = BACKUP_PREFIX + "hub"
BACKUP_TOGGLE_PREFIX = BACKUP_PREFIX + "tg:"
BACKUP_ASK_HOURS = BACKUP_PREFIX + "ask_hrs"
BACKUP_ASK_CHAT = BACKUP_PREFIX + "ask_chat"
BACKUP_SEND_NOW = BACKUP_PREFIX + "sendnow"
BACKUP_HEALTH_NOW = BACKUP_PREFIX + "health"

INPUT_TTL = 1800


def pending_admin_backup_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-adm-backup:input:{bot_id}:{chat_id}"


def clear_pending_admin_backup_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_backup_input_key(bot_id, chat_id))


def _state_icon(val: bool) -> str:
    return "🟢 روشن" if val else "🔴 خاموش"


def render_admin_features_hub(*, notice: str = "") -> CatalogMenu:
    sf = get_storefront_config()
    gw = get_gateway_runtime_config()
    al = get_alert_runtime_config()
    title = "🎛️ کلیدهای مدیریت امکانات و رابط کاربری ربات"

    body = (
        "از این بخش می‌توانید تک‌تک امکانات اضافی ربات را با یک کلیک روشن یا خاموش (پنهان) کنید:\n\n"
        f"• استعلام خودکار تراکنش‌های معلق شاپرک · {_state_icon(gw.auto_reconcile_enabled)}\n"
        f"• ارسال خودکار پیام یادآور انقضای اشتراک · {_state_icon(sf.renewal_reminders_enabled)}\n"
        f"• دکمهٔ «🔄 تمدید سریع» در خریدهای مشتری · {_state_icon(sf.renewal_purchase_button_enabled)}\n"
        f"• دکمهٔ «🛡️ درخواست گارانتی» برای مشتری · {_state_icon(sf.warranty_claims_enabled)}\n"
        f"• دکمهٔ «🔄 تعویض یک‌کلیکه از انبار» اپراتور · {_state_icon(sf.warranty_auto_replace_enabled)}\n"
        f"• سؤالات پرتکرار تعاملی پیش از ثبت تیکت · {_state_icon(sf.support_faq_enabled)} (سقف: {_number(sf.support_faq_max_items)})\n"
        f"• کیبورد ثابت میان‌بر پایین صفحهٔ ربات · {_state_icon(sf.persistent_menu_keyboard_enabled)}\n"
        f"• دکمهٔ خریدهای من در کیبورد ثابت پایین · {_state_icon(sf.persistent_menu_show_purchases)}\n"
        f"• دکمهٔ پنل مدیریت در کیبورد ثابت ادمین‌ها · {_state_icon(sf.persistent_menu_show_admin_shortcut)}\n"
        f"• فهرست رسمی دستورات تلگرام (دکمهٔ Menu) · {_state_icon(sf.telegram_commands_menu_enabled)}\n"
        f"• لینک‌های مستقیم خرید محصولات و پلن‌ها · {_state_icon(sf.deep_linking_enabled)}\n"
        f"• جست‌وجو و اشتراک‌گذاری اینلاین (@Bot) · {_state_icon(sf.inline_mode_enabled)}\n"
        f"• محافظ ضدقفل انبار (سقف رزرو باز هم‌زمان) · {_state_icon(sf.max_active_reservations_enabled)}\n"
        f"• ضداسپم نرخ کلیک و پیام کاربران · {_state_icon(sf.bot_rate_limit_enabled)}\n"
        f"• توقف اضطراری ثبت سفارش و شارژ جدید · {'🟠 متوقف!' if sf.sales_paused_enabled else '🟢 باز'}\n"
        f"• حالت تعمیرات کامل ربات · {'🟠 روشن!' if sf.maintenance_mode_enabled else '🟢 خاموش'}\n"
        f"• خروجی CSV حسابداری در پنل وب · {_state_icon(sf.web_csv_export_enabled)}\n"
        f"• بکاپ خودکار زمان‌بندی‌شده در تلگرام · {_state_icon(al.auto_backup_enabled)}"
    )

    rows = [
        [
            InlineKeyboardButton(
                text=f"🔄 استعلام خودکار شاپرک: {'فعال 🟢' if gw.auto_reconcile_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}auto_reconcile",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"⏰ پیام یادآور انقضا: {'فعال 🟢' if sf.renewal_reminders_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}renewal_rem",
            ),
            InlineKeyboardButton(
                text=f"🔄 دکمهٔ تمدید خریدها: {'نمایش 🟢' if sf.renewal_purchase_button_enabled else 'پنهان 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}renewal_btn",
            ),
        ],
        [
            InlineKeyboardButton(
                text="⚙️ تنظیمات تکمیلی یادآور تمدید و درصد تخفیف تمدید",
                callback_data=renewals_bot.OPEN_ADMIN_RENEWALS_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🛡️ گارانتی مشتری: {'نمایش 🟢' if sf.warranty_claims_enabled else 'پنهان 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}warranty_claim",
            ),
            InlineKeyboardButton(
                text=f"🔄 تعویض یک‌کلیکه: {'فعال 🟢' if sf.warranty_auto_replace_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}warranty_replace",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"❓ سؤالات پرتکرار پیش از تیکت: {'فعال 🟢' if sf.support_faq_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}faq_gate",
            ),
            InlineKeyboardButton(
                text="📝 مدیریت متن و تعداد FAQ",
                callback_data=admin_faq.OPEN_FAQ_ADMIN,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⌨️ کیبورد ثابت پایین ربات: {'فعال 🟢' if sf.persistent_menu_keyboard_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}persistent_kb",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🧾 خریدها در کیبورد: {'🟢' if sf.persistent_menu_show_purchases else '🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}kb_purchases",
            ),
            InlineKeyboardButton(
                text=f"⚙️ مدیریت در کیبورد ادمین: {'🟢' if sf.persistent_menu_show_admin_shortcut else '🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}kb_admin",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"📋 فهرست رسمی دستورات Menu: {'فعال 🟢' if sf.telegram_commands_menu_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}tg_commands",
            ),
            InlineKeyboardButton(
                text="🔄 همگام‌سازی فوری Menu",
                callback_data=FEAT_SYNC_COMMANDS,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🔗 لینک مستقیم محصولات: {'فعال 🟢' if sf.deep_linking_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}deep_links",
            ),
            InlineKeyboardButton(
                text=f"🔍 اشتراک اینلاین (@Bot): {'فعال 🟢' if sf.inline_mode_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}inline_mode",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🔒 سقف رزرو هم‌زمان: {'فعال 🟢' if sf.max_active_reservations_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}res_cap",
            ),
            InlineKeyboardButton(
                text=f"⚡ ضداسپم نرخ کلیک: {'فعال 🟢' if sf.bot_rate_limit_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}rate_lim",
            ),
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟢 پایان توقف و ازسرگیری فروش"
                    if sf.sales_paused_enabled
                    else "⏸️ توقف موقت فروش جدید"
                ),
                callback_data=f"{FEAT_TOGGLE_PREFIX}sales_pause",
            ),
            InlineKeyboardButton(
                text=(
                    "🟢 خروج از حالت تعمیرات"
                    if sf.maintenance_mode_enabled
                    else "🛠️ حالت تعمیرات ربات"
                ),
                callback_data=f"{FEAT_TOGGLE_PREFIX}maint_mode",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🛡️ تنظیمات تکمیلی امنیت، پیام تعمیرات و اپراتورها",
                callback_data=admin_security.OPEN_SECURITY_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"📥 خروجی CSV پنل وب: {'فعال 🟢' if sf.web_csv_export_enabled else 'غیرفعال 🔴'}",
                callback_data=f"{FEAT_TOGGLE_PREFIX}csv_export",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"💾 بکاپ دیتابیس و گزارش سلامت ({'خودکار روشن 🟢' if al.auto_backup_enabled else 'دستی / تنظیمات'})",
                callback_data=OPEN_BACKUP_HUB,
            )
        ],
        [
            InlineKeyboardButton(text="↩️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_features_callback(data: str) -> CatalogMenu:
    if data == OPEN_FEATURES_HUB:
        return render_admin_features_hub()

    if data.startswith(FEAT_TOGGLE_PREFIX):
        key = data[len(FEAT_TOGGLE_PREFIX):]
        if key == "auto_reconcile":
            updated = toggle_gateway_flag("auto_reconcile_enabled")
            return render_admin_features_hub(
                notice=f"✅ استعلام خودکار تراکنش‌های معلق شاپرک {'فعال شد' if updated.auto_reconcile_enabled else 'غیرفعال شد'}."
            )
        sf_map = {
            "renewal_rem": ("renewal_reminders_enabled", "ارسال خودکار یادآور انقضای اشتراک"),
            "renewal_btn": ("renewal_purchase_button_enabled", "نمایش دکمهٔ تمدید سریع در خریدهای مشتری"),
            "warranty_claim": ("warranty_claims_enabled", "دکمهٔ درخواست گارانتی مشتری"),
            "warranty_replace": ("warranty_auto_replace_enabled", "تعویض یک‌کلیکه اکانت از انبار برای اپراتور"),
            "faq_gate": ("support_faq_enabled", "نمایش سؤالات پرتکرار تعاملی پیش از ثبت تیکت"),
            "persistent_kb": ("persistent_menu_keyboard_enabled", "کیبورد ثابت میان‌بر پایین صفحهٔ ربات"),
            "kb_purchases": ("persistent_menu_show_purchases", "دکمهٔ خریدهای من در کیبورد ثابت"),
            "kb_admin": ("persistent_menu_show_admin_shortcut", "دکمهٔ پنل مدیریت در کیبورد ثابت ادمین‌ها"),
            "tg_commands": ("telegram_commands_menu_enabled", "فهرست رسمی دستورات تلگرام (Menu)"),
            "deep_links": ("deep_linking_enabled", "لینک‌های مستقیم خرید محصولات و پلن‌ها"),
            "inline_mode": ("inline_mode_enabled", "جست‌وجو و اشتراک‌گذاری اینلاین محصولات (@Bot)"),
            "res_cap": ("max_active_reservations_enabled", "محافظ ضدقفل انبار (سقف رزرو باز هم‌زمان)"),
            "rate_lim": ("bot_rate_limit_enabled", "ضداسپم نرخ کلیک و پیام کاربران"),
            "sales_pause": ("sales_paused_enabled", "توقف اضطراری ثبت سفارش و شارژ جدید"),
            "maint_mode": ("maintenance_mode_enabled", "حالت تعمیرات کامل ربات"),
            "csv_export": ("web_csv_export_enabled", "خروجی CSV حسابداری در پنل وب"),
        }
        if key in sf_map:
            field_name, label = sf_map[key]
            updated = toggle_storefront_flag(field_name)
            new_state = getattr(updated, field_name)
            extra = " (با ارسال /start کیبورد جدید اعمال می‌شود)" if key.startswith(("persistent_", "kb_")) else ""
            return render_admin_features_hub(
                notice=f"✅ {label} اکنون {'فعال شد' if new_state else 'غیرفعال (پنهان) شد'}{extra}."
            )

    return render_admin_features_hub()


# ---------------------------------------------------------------------------
# In-Bot Backup & Health Management Hub (/backup)
# ---------------------------------------------------------------------------


def render_admin_backup_hub(*, notice: str = "", include_live_health: bool = False) -> CatalogMenu:
    cfg = get_alert_runtime_config()
    resolved_target = resolve_backup_target_chat_id(cfg)
    title = "💾 مدیریت بکاپ رمزنگاری‌شده و سلامت فروشگاه"

    target_lbl = (
        f"{cfg.backup_target_chat_id} (اختصاصی)"
        if cfg.backup_target_chat_id
        else (f"{resolved_target} (ادمین پیش‌فرض)" if resolved_target else "⚠️ تنظیم‌نشده")
    )
    body_lines = [
        f"• بکاپ خودکار زمان‌بندی‌شده · {_state_icon(cfg.auto_backup_enabled)}",
        f"• فاصلهٔ ارسال خودکار · هر {_number(cfg.auto_backup_interval_hours)} ساعت",
        f"• رمزنگاری فایل بکاپ (Fernet-HKDF) · {_state_icon(cfg.backup_encrypt_archive)}",
        f"• پیوست خلاصهٔ سلامت همراه بکاپ · {_state_icon(cfg.auto_health_report_enabled)}",
        f"• مقصد ارسال خودکار · {target_lbl}",
    ]
    if include_live_health:
        body_lines.extend(["", build_shop_health_summary_text(cfg=cfg)])

    rows = [
        [
            InlineKeyboardButton(
                text="📥 دریافت فوری فایل بکاپ دیتابیس در همین گفت‌وگو",
                callback_data=BACKUP_SEND_NOW,
            )
        ],
        [
            InlineKeyboardButton(
                text="🩺 مشاهدهٔ زندهٔ گزارش سلامت فروشگاه و صف‌ها",
                callback_data=BACKUP_HEALTH_NOW,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🔴 خاموش‌کردن بکاپ خودکار زمان‌بندی‌شده"
                    if cfg.auto_backup_enabled
                    else "🟢 روشن‌کردن بکاپ خودکار زمان‌بندی‌شده"
                ),
                callback_data=f"{BACKUP_TOGGLE_PREFIX}auto",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🔒 رمزنگاری فایل: {'روشن 🟢' if cfg.backup_encrypt_archive else 'خاموش 🔴'}",
                callback_data=f"{BACKUP_TOGGLE_PREFIX}enc",
            ),
            InlineKeyboardButton(
                text=f"🩺 گزارش سلامت: {'روشن 🟢' if cfg.auto_health_report_enabled else 'خاموش 🔴'}",
                callback_data=f"{BACKUP_TOGGLE_PREFIX}hlth",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⏱️ بازهٔ بکاپ ({_number(cfg.auto_backup_interval_hours)} ساعت)",
                callback_data=BACKUP_ASK_HOURS,
            ),
            InlineKeyboardButton(
                text="🎯 تغییر چت مقصد بکاپ",
                callback_data=BACKUP_ASK_CHAT,
            ),
        ],
        [
            InlineKeyboardButton(text="🎛️ کلیدهای امکانات ربات", callback_data=OPEN_FEATURES_HUB),
            InlineKeyboardButton(text="⚙️ پنل مدیریت", callback_data="catalog:adm:open"),
        ],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(body_lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_backup_prompt(*, title: str, prompt: str, error_notice: str = "") -> CatalogMenu:
    sections = [s for s in (f"❌ {error_notice}" if error_notice else "", prompt) if s]
    rows = [
        [
            InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_BACKUP_HUB),
            _button(HOME_LABEL, HOME),
        ]
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_backup_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_BACKUP_HUB:
        clear_pending_admin_backup_input(bot_id, chat_id)
        return render_admin_backup_hub()

    if data == BACKUP_HEALTH_NOW:
        clear_pending_admin_backup_input(bot_id, chat_id)
        return render_admin_backup_hub(notice="✅ گزارش سلامت فروشگاه بروزرسانی شد.", include_live_health=True)

    if data.startswith(BACKUP_TOGGLE_PREFIX):
        clear_pending_admin_backup_input(bot_id, chat_id)
        key = data[len(BACKUP_TOGGLE_PREFIX):]
        tmap = {
            "auto": ("auto_backup_enabled", "ارسال خودکار زمان‌بندی‌شده بکاپ"),
            "enc": ("backup_encrypt_archive", "رمزنگاری فایل بکاپ (Fernet)"),
            "hlth": ("auto_health_report_enabled", "پیوست گزارش سلامت همراه بکاپ"),
        }
        if key in tmap:
            field_name, label = tmap[key]
            updated = toggle_alert_flag(field_name)
            return render_admin_backup_hub(
                notice=f"✅ {label} اکنون {'فعال شد' if getattr(updated, field_name) else 'غیرفعال شد'}."
            )

    if data == BACKUP_ASK_HOURS:
        cache.set(pending_admin_backup_input_key(bot_id, chat_id), ("hours", message_id), INPUT_TTL)
        return _render_backup_prompt(
            title="⏱️ تنظیم فاصلهٔ زمانی ارسال خودکار بکاپ",
            prompt="فاصلهٔ زمانی بین هر بکاپ خودکار را به ساعت (بین ۱ تا ۱۶۸ ساعت، مثلاً 12 یا 24) وارد کنید:",
        )

    if data == BACKUP_ASK_CHAT:
        cache.set(pending_admin_backup_input_key(bot_id, chat_id), ("chat", message_id), INPUT_TTL)
        return _render_backup_prompt(
            title="🎯 تنظیم شناسهٔ گفت‌وگو یا کانال خصوصی مقصد بکاپ",
            prompt=(
                "شناسهٔ عددی گفت‌وگو یا کانال خصوصی (مثلاً -1001234567890) را وارد کنید.\n"
                "برای بازگشت به گفت‌وگوی خصوصی ادمین اصلی، عدد 0 را بفرستید:"
            ),
        )

    return render_admin_backup_hub()


def apply_typed_admin_backup_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    try:
        mode = pending_state[0]
        if mode == "hours":
            try:
                updated = set_backup_interval_hours(raw_text or "")
            except ValidationError as exc:
                return _render_backup_prompt(
                    title="⏱️ تنظیم فاصلهٔ زمانی ارسال خودکار بکاپ",
                    prompt="عددی بین ۱ تا ۱۶۸ ساعت وارد کنید:",
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_backup_input(bot_id, chat_id)
            return render_admin_backup_hub(
                notice=f"✅ فاصلهٔ زمانی بکاپ خودکار روی هر {_number(updated.auto_backup_interval_hours)} ساعت تنظیم شد."
            )

        if mode == "chat":
            try:
                updated = set_backup_target_chat_from_input(raw_text or "")
            except ValidationError as exc:
                return _render_backup_prompt(
                    title="🎯 تنظیم شناسهٔ گفت‌وگو یا کانال خصوصی مقصد بکاپ",
                    prompt="شناسهٔ عددی معتبر (یا 0 برای پیش‌فرض) وارد کنید:",
                    error_notice=" ".join(exc.messages),
                )
            clear_pending_admin_backup_input(bot_id, chat_id)
            dest = f"{updated.backup_target_chat_id}" if updated.backup_target_chat_id else "ادمین اصلی ربات"
            return render_admin_backup_hub(notice=f"✅ مقصد ارسال بکاپ خودکار روی «{dest}» تنظیم شد.")

        clear_pending_admin_backup_input(bot_id, chat_id)
        return render_admin_backup_hub()
    finally:
        connections.close_all()
