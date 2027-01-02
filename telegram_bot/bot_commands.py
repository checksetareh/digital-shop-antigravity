"""Persistent bottom ReplyKeyboardMarkup builder and official Telegram SetMyCommands menu sync."""

import asyncio

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from django.conf import settings
from django.db import connections

from catalog.selectors import StorefrontConfig, get_storefront_config
from orders.bot_permissions import (
    ROLE_OWNER,
    SCOPE_C2C_REVIEW,
    SCOPE_COUPONS,
    SCOPE_MANUAL_FULFILL,
    SCOPE_STOCK,
    SCOPE_SUPER,
    SCOPE_TICKETS,
    has_bot_permission,
    resolve_bot_staff_role,
)
from orders.loyalty import LoyaltyRuntimeConfig, get_loyalty_runtime_config
from orders.models import Customer
from orders.vip import active_banned_customers_q


BTN_STOREFRONT = "🛍️ ویترین محصولات"
BTN_ACCOUNT = "👤 حساب و کیف‌پول"
BTN_PURCHASES = "🧾 خریدهای من"
BTN_SUPPORT = "🎫 پشتیبانی"
BTN_INVITE = "🎁 دعوت و هدیه"
BTN_ADMIN = "⚙️ پنل مدیریت"

ALL_PERSISTENT_MENU_BUTTONS = frozenset(
    {
        BTN_STOREFRONT,
        BTN_ACCOUNT,
        BTN_PURCHASES,
        BTN_SUPPORT,
        BTN_INVITE,
        BTN_ADMIN,
    }
)


def build_persistent_main_keyboard(
    *,
    is_admin: bool = False,
    cfg: StorefrontConfig | None = None,
    loyalty_cfg: LoyaltyRuntimeConfig | None = None,
) -> ReplyKeyboardMarkup | None:
    """Build the persistent bottom shortcut bar when enabled in StorefrontSettings."""
    cfg = get_storefront_config() if cfg is None else cfg
    if not cfg.persistent_menu_keyboard_enabled:
        return None
    loyalty_cfg = get_loyalty_runtime_config() if loyalty_cfg is None else loyalty_cfg

    rows: list[list[KeyboardButton]] = [
        [KeyboardButton(text=BTN_STOREFRONT), KeyboardButton(text=BTN_ACCOUNT)],
    ]
    second_row: list[KeyboardButton] = []
    if cfg.persistent_menu_show_purchases:
        second_row.append(KeyboardButton(text=BTN_PURCHASES))
    if cfg.support_tickets_enabled:
        second_row.append(KeyboardButton(text=BTN_SUPPORT))
    if second_row:
        rows.append(second_row)

    third_row: list[KeyboardButton] = []
    if loyalty_cfg.referral_enabled or loyalty_cfg.cashback_enabled:
        third_row.append(KeyboardButton(text=BTN_INVITE))
    if is_admin and cfg.persistent_menu_show_admin_shortcut:
        third_row.append(KeyboardButton(text=BTN_ADMIN))
    if third_row:
        rows.append(third_row)

    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="یکی از بخش‌های فروشگاه را انتخاب کنید…",
    )


def resolve_post_prompt_reply_markup_sync(*, telegram_id: int, is_admin: bool = False):
    """Return persistent ReplyKeyboardMarkup if enabled, else ReplyKeyboardRemove (e.g. after Share Contact)."""
    try:
        kb = build_persistent_main_keyboard(is_admin=is_admin)
        return kb if kb is not None else ReplyKeyboardRemove(remove_keyboard=True)
    finally:
        connections.close_all()


def _load_commands_sync_snapshot() -> tuple[StorefrontConfig, LoyaltyRuntimeConfig, dict[int, str]]:
    try:
        cfg = get_storefront_config()
        loyalty_cfg = get_loyalty_runtime_config()
        staff_roles: dict[int, str] = {}
        db_admins = (
            Customer.objects.filter(is_bot_admin=True, telegram_id__gt=0)
            .exclude(active_banned_customers_q())
            .only("telegram_id", "bot_admin_role")
        )
        for cust in db_admins:
            if cust.telegram_id and cust.telegram_id > 0:
                staff_roles[int(cust.telegram_id)] = cust.bot_admin_role or Customer.BotAdminRole.FULL_ADMIN
        for uid in settings.BOT_ADMIN_IDS:
            if isinstance(uid, int) and uid > 0:
                staff_roles[int(uid)] = ROLE_OWNER
        return cfg, loyalty_cfg, staff_roles
    finally:
        connections.close_all()


def build_public_bot_commands(
    cfg: StorefrontConfig,
    loyalty_cfg: LoyaltyRuntimeConfig,
) -> list[BotCommand]:
    cmds = [
        BotCommand(command="start", description="🛍️ صفحه اول و ویترین محصولات"),
        BotCommand(command="wallet", description="👤 حساب من، کیف‌پول و خریدها"),
    ]
    if cfg.support_tickets_enabled:
        cmds.append(BotCommand(command="support", description="🎫 پشتیبانی و ثبت تیکت"))
    if loyalty_cfg.referral_enabled or loyalty_cfg.cashback_enabled:
        cmds.append(BotCommand(command="invite", description="🎁 لینک دعوت دوستان و پاداش"))
    return cmds


def build_admin_bot_commands(
    cfg: StorefrontConfig,
    loyalty_cfg: LoyaltyRuntimeConfig,
    *,
    role: str = ROLE_OWNER,
) -> list[BotCommand]:
    cmds = list(build_public_bot_commands(cfg, loyalty_cfg))
    cmds.append(BotCommand(command="admin", description="⚙️ پنل اصلی مدیریت ربات"))

    is_super = role in (ROLE_OWNER, Customer.BotAdminRole.FULL_ADMIN)
    can_stock = is_super or role == Customer.BotAdminRole.STOCK_MGR
    can_c2c = is_super or role in (Customer.BotAdminRole.OPS_ALL, Customer.BotAdminRole.C2C_OP)
    can_tickets = is_super or role in (Customer.BotAdminRole.OPS_ALL, Customer.BotAdminRole.SUPPORT_OP)
    can_manual = is_super or role in (Customer.BotAdminRole.OPS_ALL, Customer.BotAdminRole.SUPPORT_OP)

    if is_super:
        cmds.append(BotCommand(command="crypto", description="🪙 درگاه‌های کریپتو و نرخ دلار"))
        cmds.append(BotCommand(command="faq", description="❓ مدیریت متن و تعداد سؤالات پرتکرار"))
        cmds.append(BotCommand(command="features", description="🎛️ روشن و خاموش کردن امکانات ربات"))
        cmds.append(BotCommand(command="security", description="🛡️ امنیت، توقف فروش و حالت تعمیرات"))
        cmds.append(BotCommand(command="operators", description="👨‍💻 مدیریت اپراتورها و سطح دسترسی"))
    if can_stock:
        cmds.append(BotCommand(command="stock", description="📥 شارژ سریع انبار اکانت و قیمت‌ها"))
    if is_super:
        cmds.append(BotCommand(command="coupons", description="🎟️ ساخت و مدیریت کدهای تخفیف"))
    if can_c2c:
        cmds.append(BotCommand(command="cards", description="💳 کارت‌به‌کارت و صف تأیید رسیدها"))
    if can_tickets:
        cmds.append(BotCommand(command="tickets", description="🎧 تیکت‌های پشتیبانی و گارانتی"))
    if can_manual:
        cmds.append(BotCommand(command="manual", description="👨‍💻 سفارش‌های تحویل دستی منتظر اپراتور"))
    if is_super:
        cmds.extend(
            [
                BotCommand(command="renewals", description="⏰ یادآور انقضا و تمدید اشتراک"),
                BotCommand(command="backup", description="💾 بکاپ فوری دیتابیس و گزارش سلامت"),
                BotCommand(command="report", description="📊 گزارش مالی و آمار فروش"),
                BotCommand(command="users", description="👥 مدیریت کاربران، VIP و مسدودسازی"),
                BotCommand(command="broadcast", description="📣 ارسال پیام همگانی هدفمند"),
            ]
        )
    return cmds


async def sync_telegram_bot_commands(bot: Bot) -> dict[str, int | bool]:
    """Synchronize (or clear when disabled) official Telegram BotCommand menus for public & role-scoped staff chats."""
    cfg, loyalty_cfg, staff_roles = await asyncio.to_thread(_load_commands_sync_snapshot)
    if not cfg.telegram_commands_menu_enabled:
        try:
            await bot.delete_my_commands(scope=BotCommandScopeDefault())
        except TelegramAPIError:
            pass
        cleared_admins = 0
        for aid in sorted(staff_roles):
            try:
                await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=aid))
                cleared_admins += 1
            except TelegramAPIError:
                continue
        return {
            "enabled": False,
            "public_count": 0,
            "admin_chats_synced": cleared_admins,
        }

    public_cmds = build_public_bot_commands(cfg, loyalty_cfg)
    await bot.set_my_commands(commands=public_cmds, scope=BotCommandScopeDefault())
    synced_admins = 0
    for aid, role in sorted(staff_roles.items()):
        try:
            role_cmds = build_admin_bot_commands(cfg, loyalty_cfg, role=role)
            await bot.set_my_commands(commands=role_cmds, scope=BotCommandScopeChat(chat_id=aid))
            synced_admins += 1
        except TelegramAPIError:
            continue
    return {
        "enabled": True,
        "public_count": len(public_cmds),
        "admin_chats_synced": synced_admins,
    }
