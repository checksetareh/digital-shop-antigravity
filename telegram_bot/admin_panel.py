"""In-bot Telegram admin panel (/admin & /panel) for toggling Zibal, Zarinpal, and Stars live."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.conf import settings

from catalog.models import DiscountCode, RequiredJoinTarget, SupplierProvider, SupportFaqItem, TOMAN_UNIT
from catalog.selectors import get_storefront_config
from orders.crypto_gateways import is_ccpayment_ready, is_cryptobot_ready
from orders.exchange_rates import format_usd_cents, get_usd_exchange_rate_snapshot
from orders.gateways import (
    get_gateway_runtime_config,
    is_zarinpal_ready,
    is_zibal_ready,
    toggle_gateway_flag,
    toman_routing_status_label,
)
from orders.alerts import get_alert_runtime_config
from orders.bot_permissions import (
    ROLE_PERMISSION_DENIED_NOTICE,
    SCOPE_ANY_STAFF,
    SCOPE_C2C_REVIEW,
    SCOPE_COUPONS,
    SCOPE_MANUAL_FULFILL,
    SCOPE_STOCK,
    SCOPE_SUPER,
    SCOPE_TICKETS,
    bot_role_display_label,
    has_bot_permission,
    resolve_bot_staff_role,
)
from orders.card_to_card import pending_c2c_submissions_queryset
from orders.loyalty import get_loyalty_runtime_config
from orders.manual_fulfillment import waiting_manual_orders
from orders.phone_verification import phone_scope_label, phone_verification_summary_stats
from orders.suppliers import failed_or_fallback_supplier_orders
from orders.models import (
    BroadcastCampaign,
    Customer,
    DestinationBankCard,
    PaymentGatewaySettings,
    StockWaitlistEntry,
    SupportTicket,
)
from orders.reporting import build_financial_dashboard_report, resolve_report_window
from orders.support import toggle_support_tickets_flag
from orders.vip import active_banned_customers_q, get_vip_runtime_config, get_vip_tier_distribution_stats
from orders.wallet_topups import toggle_store_credit_flag
from . import (
    admin_alerts,
    admin_broadcast,
    admin_bulk,
    admin_crypto,
    admin_faq,
    admin_features,
    admin_joins,
    admin_manual_orders,
    admin_security,
    admin_stock_catalog,
    admin_suppliers,
    admin_users_vip,
    card_to_card_bot,
    loyalty_bot,
    phone_verification_bot,
    renewals_bot,
    support_tickets,
)
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


PREFIX = "catalog:adm:"
OPEN_PANEL = PREFIX + "open"
TOGGLE_PREFIX = PREFIX + "toggle:"
REPORT_PREFIX = PREFIX + "rep:"
DENIED_NOTICE = "شما مجوز دسترسی به پنل مدیریت ربات را ندارید."

_BOT_REPORT_PERIODS = (
    ("today", "امروز"),
    ("7d", "۷ روز"),
    ("30d", "۳۰ روز"),
    ("all", "کل دوره"),
)

_TOGGLE_MAP = {
    "zibal": ("zibal_enabled", "درگاه زیبال"),
    "zarinpal": ("zarinpal_enabled", "درگاه زرین‌پال"),
    "stars": ("stars_enabled", "پرداخت استارز (Stars)"),
    "c2c": ("card_to_card_enabled", "پرداخت کارت‌به‌کارت"),
    "cryptobot": ("cryptobot_enabled", "درگاه کریپتوبات تلگرام"),
    "ccpayment": ("ccpayment_enabled", "درگاه کریپتوی CCPayment"),
}


def is_authorized_bot_admin(
    telegram_id: int | None,
    *,
    scope: str = SCOPE_ANY_STAFF,
    customer: Customer | None = None,
) -> bool:
    return has_bot_permission(telegram_id, scope, customer=customer)


def _mode_label(mode: str) -> str:
    return "واقعی" if mode == PaymentGatewaySettings.GatewayMode.LIVE else "آزمایشی"


def render_bot_admin_panel(*, viewer_telegram_id: int | None = None, notice: str = "") -> CatalogMenu:
    if viewer_telegram_id is not None and not has_bot_permission(viewer_telegram_id, SCOPE_SUPER):
        role = resolve_bot_staff_role(viewer_telegram_id)
        role_lbl = bot_role_display_label(role)
        title = "👨‍💻 پنل عملیات اپراتوری ربات"
        can_c2c = has_bot_permission(viewer_telegram_id, SCOPE_C2C_REVIEW)
        can_tickets = has_bot_permission(viewer_telegram_id, SCOPE_TICKETS)
        can_manual = has_bot_permission(viewer_telegram_id, SCOPE_MANUAL_FULFILL)
        can_stock = has_bot_permission(viewer_telegram_id, SCOPE_STOCK)

        op_lines = [f"• نقش فعال شما · {role_lbl}"]
        op_rows: list[list[InlineKeyboardButton]] = []
        if can_c2c:
            pending_c2c_cnt = pending_c2c_submissions_queryset().count()
            op_lines.append(f"• رسیدهای کارت‌به‌کارت منتظر بررسی · {_number(pending_c2c_cnt)} مورد")
            op_rows.append([
                InlineKeyboardButton(
                    text=(
                        f"💳 صف تأیید رسیدهای کارت‌به‌کارت ({_number(pending_c2c_cnt)} منتظر)"
                        if pending_c2c_cnt
                        else "💳 صف تأیید رسیدهای کارت‌به‌کارت (خالی)"
                    ),
                    callback_data=card_to_card_bot.OPEN_C2C_HUB,
                )
            ])
        if can_tickets:
            open_tickets_cnt = SupportTicket.objects.filter(status=SupportTicket.Status.OPEN).count()
            op_lines.append(f"• تیکت‌های پشتیبانی منتظر پاسخ · {_number(open_tickets_cnt)} مورد")
            op_rows.append([
                InlineKeyboardButton(
                    text=f"🎫 تیکت‌های پشتیبانی و گارانتی ({_number(open_tickets_cnt)} باز)",
                    callback_data="catalog:adm:tlist:open:1",
                )
            ])
        if can_manual:
            waiting_manual_cnt = waiting_manual_orders().count()
            op_lines.append(f"• سفارش‌های تحویل دستی منتظر اپراتور · {_number(waiting_manual_cnt)} مورد")
            op_rows.append([
                InlineKeyboardButton(
                    text=f"👨‍💻 صف سفارش‌های تحویل دستی ({_number(waiting_manual_cnt)} منتظر)",
                    callback_data=admin_manual_orders.OPEN_MANUAL_HUB,
                )
            ])
        if can_stock:
            waiting_stock_cnt = StockWaitlistEntry.objects.filter(status=StockWaitlistEntry.Status.WAITING).count()
            active_suppliers_cnt = SupplierProvider.objects.filter(is_active=True).count()
            supplier_issues_cnt = failed_or_fallback_supplier_orders().count()
            op_lines.append(f"• مشتریان منتظر موجود شدن (خبرم کن) · {_number(waiting_stock_cnt)} نفر")
            op_rows.append([
                InlineKeyboardButton(
                    text=(
                        f"📥 انبار اکانت، قیمت‌ها و لینک کانال (🔔 {_number(waiting_stock_cnt)})"
                        if waiting_stock_cnt
                        else "📥 انبار اکانت، قیمت‌ها و لینک کانال"
                    ),
                    callback_data=admin_stock_catalog.OPEN_STOCK_HUB,
                )
            ])
            op_rows.append([
                InlineKeyboardButton(
                    text=(
                        f"🌐 تأمین‌کنندگان API ({_number(active_suppliers_cnt)} فعال · ⚠️ {_number(supplier_issues_cnt)})"
                        if supplier_issues_cnt
                        else f"🌐 تأمین‌کنندگان API ({_number(active_suppliers_cnt)} فعال)"
                    ),
                    callback_data=admin_suppliers.OPEN_SUPPLIERS_HUB,
                )
            ])
            op_rows.append([
                InlineKeyboardButton(
                    text="📦 تنظیمات خرید تعدادی",
                    callback_data=admin_bulk.OPEN_BULK_ADMIN,
                )
            ])
        op_rows.append([_button(HOME_LABEL, HOME)])
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(
            _message(title, notice, "\n".join(op_lines), "یکی از بخش‌های مجاز نقش خود را انتخاب کنید:"),
            InlineKeyboardMarkup(inline_keyboard=op_rows),
            [bold],
        )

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
    storefront_cfg = get_storefront_config()
    wallet_enabled = storefront_cfg.store_credit_enabled
    wallet_state = "🟢 فعال" if wallet_enabled else "🔴 غیرفعال"
    tickets_enabled = storefront_cfg.support_tickets_enabled
    tickets_state = "🟢 فعال" if tickets_enabled else "🔴 غیرفعال"
    open_tickets_cnt = SupportTicket.objects.filter(status=SupportTicket.Status.OPEN).count()
    active_faqs_cnt = SupportFaqItem.objects.active().count()
    faq_state = (
        f"🟢 فعال ({_number(active_faqs_cnt)} سؤال · سقف نمایش: {_number(storefront_cfg.support_faq_max_items)})"
        if (storefront_cfg.support_faq_enabled and active_faqs_cnt > 0)
        else ("⚪ آماده (بدون سؤال فعال)" if storefront_cfg.support_faq_enabled else "🔴 غیرفعال")
    )
    alert_cfg = get_alert_runtime_config()
    alert_state = (
        f"🟢 روشن (حد موجودی اندک: {_number(alert_cfg.low_stock_threshold)} عدد)"
        if alert_cfg.enabled and alert_cfg.target_chat_id
        else ("🟡 روشن (بدون گروه مقصد)" if alert_cfg.enabled else "🔴 خاموش")
    )
    active_joins_cnt = RequiredJoinTarget.objects.active().count()
    join_state = (
        f"🟢 فعال ({_number(active_joins_cnt)} کانال/گروه الزامی)"
        if storefront_cfg.forced_join_enabled and active_joins_cnt > 0
        else ("⚪ آماده (بدون کانال/گروه فعال)" if storefront_cfg.forced_join_enabled else "🔴 غیرفعال")
    )
    loyalty_cfg = get_loyalty_runtime_config()
    loyalty_parts = []
    if loyalty_cfg.referral_enabled:
        loyalty_parts.append("دعوت فعال")
    if loyalty_cfg.cashback_enabled:
        loyalty_parts.append(f"کش‌بک {_number(loyalty_cfg.cashback_percent)}٪")
    loyalty_state = f"🟢 ({' · '.join(loyalty_parts)})" if loyalty_parts else "🔴 غیرفعال"
    running_bc_cnt = BroadcastCampaign.objects.filter(status=BroadcastCampaign.Status.RUNNING).count()
    waiting_manual_cnt = waiting_manual_orders().count()
    active_suppliers_cnt = SupplierProvider.objects.filter(is_active=True).count()
    supplier_issues_cnt = failed_or_fallback_supplier_orders().count()
    vip_cfg = get_vip_runtime_config()
    vip_stats = get_vip_tier_distribution_stats(vip_cfg)
    vip_state = "🟢 فعال" if vip_cfg.vip_tiers_enabled else "🔴 غیرفعال (فقط دستی/اختصاصی)"
    bulk_presets_str = "، ".join(_number(p) for p in storefront_cfg.bulk_preset_quantities)
    bulk_state = (
        f"🟢 فعال ({bulk_presets_str} عدد"
        + (" + دلخواه)" if storefront_cfg.bulk_custom_quantity_enabled else ")")
        if storefront_cfg.bulk_purchase_enabled
        else "🔴 غیرفعال"
    )
    active_c2c_cards_cnt = DestinationBankCard.objects.active().count()
    pending_c2c_cnt = pending_c2c_submissions_queryset().count()
    waiting_stock_cnt = StockWaitlistEntry.objects.filter(status=StockWaitlistEntry.Status.WAITING).count()
    active_coupons_cnt = DiscountCode.objects.usable_now().count()
    pv_stats = phone_verification_summary_stats()
    pv_state = (
        f"🟢 فعال ({'ایران +989' if cfg.phone_verification_iran_only else 'بین‌المللی'} · {_number(pv_stats['verified_count'])} تأییدشده)"
        if cfg.phone_verification_enabled
        else f"🔴 غیرفعال ({_number(pv_stats['verified_count'])} تأییدشده)"
    )
    c2c_state = (
        f"🟢 فعال ({_number(active_c2c_cards_cnt)} کارت فعال)"
        if (cfg.card_to_card_enabled and active_c2c_cards_cnt > 0)
        else ("🟡 فعال (بدون کارت مقصد)" if cfg.card_to_card_enabled else "🔴 غیرفعال")
    )
    cb_state = (
        "🟢 فعال"
        if (cfg.cryptobot_enabled and is_cryptobot_ready(cfg))
        else ("🟡 روشن (بدون توکن)" if cfg.cryptobot_enabled else "🔴 غیرفعال")
    )
    ccp_state = (
        "🟢 فعال"
        if (cfg.ccpayment_enabled and is_ccpayment_ready(cfg))
        else ("🟡 روشن (بدون کلید)" if cfg.ccpayment_enabled else "🔴 غیرفعال")
    )
    fx_snap = get_usd_exchange_rate_snapshot(allow_network=False)

    summary = (
        f"وضعیت درگاه تومانی · {toman_routing_status_label(cfg)}\n\n"
        f"• کریپتوبات (@CryptoBot) · {cb_state} | CCPayment · {ccp_state}\n"
        f"• نرخ پایهٔ دلار · {_number(fx_snap.base_rate_toman)} ت × {_number(fx_snap.toman_price_rate_percent)}٪ = {_number(fx_snap.effective_rate_toman)} ت\n"
        f"• زیبال ({_mode_label(cfg.zibal_mode)}) · {zibal_state}{zibal_ready}\n"
        f"• زرین‌پال ({_mode_label(cfg.zarinpal_mode)}) · {zarinpal_state}{zarinpal_ready}\n"
        f"• کارت‌به‌کارت بانکی · {c2c_state}"
        + (f" (⏳ {_number(pending_c2c_cnt)} منتظر تأیید)" if pending_c2c_cnt else "")
        + "\n"
        f"• تلگرام استارز · {stars_state}{stars_rate}\n"
        f"• کیف‌پول فروشگاه · {wallet_state}\n"
        f"• خرید تعدادی در یک سفارش · {bulk_state}\n"
        f"• تیکت پشتیبانی دوطرفه · {tickets_state}\n"
        f"• سؤالات پرتکرار پیش از تیکت (FAQ) · {faq_state}\n"
        f"• اعلان خودکار گروه · {alert_state}\n"
        f"• عضویت اجباری کانال و گروه · {join_state}\n"
        f"• دعوت از دوستان و کش‌بک · {loyalty_state}\n"
        f"• سطوح کاربری VIP و همکار · {vip_state}\n"
        f"• کاربران مسدود فعال (Ban) · {_number(vip_stats['banned'])} نفر\n"
        f"• سفارش‌های تحویل دستی منتظر اپراتور · {_number(waiting_manual_cnt)} مورد\n"
        f"• تأمین‌کنندگان API فروش مجدد · {_number(active_suppliers_cnt)} فعال"
        + (f" (⚠️ {_number(supplier_issues_cnt)} نیازمند تلاش مجدد)" if supplier_issues_cnt else "")
        + f"\n• لیست انتظار موجود شدن (خبرم کن) · {_number(waiting_stock_cnt)} نفر"
        + f"\n• کدهای تخفیف فعال · {_number(active_coupons_cnt)} کد"
        + f"\n• احراز هویت شماره موبایل · {pv_state}"
        + f"\n• استعلام خودکار تراکنش شاپرک · {'🟢 فعال' if cfg.auto_reconcile_enabled else '🔴 غیرفعال'}"
        + f"\n• یادآور انقضا / دکمهٔ تمدید خریدها · {'🟢 فعال' if storefront_cfg.renewal_reminders_enabled else '🔴 غیرفعال'} / {'🟢 نمایش' if storefront_cfg.renewal_purchase_button_enabled else '🔴 پنهان'}"
        + f"\n• کیبورد ثابت پایین ربات · {'🟢 فعال' if storefront_cfg.persistent_menu_keyboard_enabled else '🔴 غیرفعال'}"
        + f"\n• بکاپ خودکار تلگرام · {'🟢 فعال' if alert_cfg.auto_backup_enabled else '⚪ دستی'}"
        + f"\n• حالت تعمیرات / توقف فروش · {'🟠 تعمیرات روشن!' if storefront_cfg.maintenance_mode_enabled else ('🟠 توقف فروش!' if storefront_cfg.sales_paused_enabled else '🟢 باز و عادی')}"
        + f"\n• سقف رزرو باز هم‌زمان · {'🟢 ' + _number(storefront_cfg.max_active_reservations_per_customer) + ' سفارش' if storefront_cfg.max_active_reservations_enabled else '🔴 غیرفعال'}"
    )
    hint = "با لمس هر دکمه، وضعیت فعال یا غیرفعال بودن آن گزینه بلافاصله در دیتابیس تغییر می‌کند."
    text = _message(title, notice, summary, hint)

    rows = [
        [
            InlineKeyboardButton(
                text="📊 گزارش مالی و آمار فروش",
                callback_data=f"{REPORT_PREFIX}30d",
            ),
            InlineKeyboardButton(
                text="🎛️ کلیدهای امکانات ربات",
                callback_data=admin_features.OPEN_FEATURES_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🪙 درگاه‌های کریپتو و نرخ دلار ({_number(fx_snap.toman_price_rate_percent)}٪)",
                callback_data=admin_crypto.OPEN_CRYPTO_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟠 امنیت، توقف فروش و تعمیرات (فعال!)"
                    if (storefront_cfg.maintenance_mode_enabled or storefront_cfg.sales_paused_enabled)
                    else "🛡️ امنیت، توقف فروش و حالت تعمیرات"
                ),
                callback_data=admin_security.OPEN_SECURITY_HUB,
            ),
            InlineKeyboardButton(
                text="👨‍💻 اپراتورها و سطح دسترسی",
                callback_data=admin_security.OPEN_OPERATORS_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text="⏰ یادآور انقضا و تمدید اشتراک",
                callback_data=renewals_bot.OPEN_ADMIN_RENEWALS_HUB,
            ),
            InlineKeyboardButton(
                text="💾 بکاپ فوری و سلامت فروشگاه",
                callback_data=admin_features.OPEN_BACKUP_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"💳 کارت‌به‌کارت و صف تأیید ({_number(pending_c2c_cnt)} منتظر تأیید)"
                    if pending_c2c_cnt
                    else f"💳 مدیریت کارت‌به‌کارت ({_number(active_c2c_cards_cnt)} کارت فعال)"
                ),
                callback_data=card_to_card_bot.OPEN_C2C_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"📥 انبار اکانت و قیمت‌ها (🔔 {_number(waiting_stock_cnt)} منتظر)"
                    if waiting_stock_cnt
                    else "📥 شارژ سریع انبار اکانت و قیمت‌ها"
                ),
                callback_data=admin_stock_catalog.OPEN_STOCK_HUB,
            ),
            InlineKeyboardButton(
                text=f"🎟️ کدهای تخفیف ({_number(active_coupons_cnt)} فعال)",
                callback_data=admin_stock_catalog.OPEN_COUPONS_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🎫 تیکت‌های پشتیبانی ({_number(open_tickets_cnt)} منتظر پاسخ)",
                callback_data="catalog:adm:tlist:open:1",
            ),
            InlineKeyboardButton(
                text=f"❓ سؤالات پرتکرار ({_number(active_faqs_cnt)} فعال)",
                callback_data=admin_faq.OPEN_FAQ_ADMIN,
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"👨‍💻 محصولات تحویل دستی و سفارش‌ها ({_number(waiting_manual_cnt)} منتظر)",
                callback_data=admin_manual_orders.OPEN_MANUAL_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"🌐 تأمین‌کنندگان API و فروش مجدد ({_number(active_suppliers_cnt)} فعال · ⚠️ {_number(supplier_issues_cnt)})"
                    if supplier_issues_cnt
                    else f"🌐 تأمین‌کنندگان API و فروش مجدد ({_number(active_suppliers_cnt)} فعال)"
                ),
                callback_data=admin_suppliers.OPEN_SUPPLIERS_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"📦 تنظیمات خرید تعدادی ({bulk_presets_str})",
                callback_data=admin_bulk.OPEN_BULK_ADMIN,
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"📱 احراز موبایل ضدتقلب: فعال ({_number(pv_stats['verified_count'])} تأییدشده)"
                    if cfg.phone_verification_enabled
                    else "📱 تنظیمات احراز موبایل ضدتقلب (غیرفعال)"
                ),
                callback_data=phone_verification_bot.OPEN_ADMIN_PV_HUB,
            )
        ],
        [
            InlineKeyboardButton(
                text="👑 سطوح VIP و همکار",
                callback_data=admin_users_vip.OPEN_VIP_HUB,
            ),
            InlineKeyboardButton(
                text=(
                    f"👥 کاربران و Ban ({_number(vip_stats['banned'])} مسدود)"
                    if vip_stats["banned"]
                    else "👥 مدیریت کاربران و Ban"
                ),
                callback_data=admin_users_vip.OPEN_USERS_HUB,
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔔 تنظیمات اعلان خودکار گروه",
                callback_data=admin_alerts.OPEN_ALERTS,
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🔒 عضویت اجباری کانال و گروه ({_number(active_joins_cnt)} فعال)",
                callback_data=admin_joins.OPEN_JOINS,
            )
        ],
        [
            InlineKeyboardButton(
                text="🎁 دعوت از دوستان و کش‌بک",
                callback_data=loyalty_bot.OPEN_LOYALTY_ADMIN,
            ),
            InlineKeyboardButton(
                text=(
                    f"📣 پیام همگانی ({_number(running_bc_cnt)} در حال ارسال)"
                    if running_bc_cnt
                    else "📣 ارسال پیام همگانی"
                ),
                callback_data=admin_broadcast.OPEN_BROADCAST,
            ),
        ],
        [
            InlineKeyboardButton(
                text=("🟢 CryptoBot: فعال" if cfg.cryptobot_enabled else "🔴 CryptoBot: غیرفعال"),
                callback_data=f"{TOGGLE_PREFIX}cryptobot",
            ),
            InlineKeyboardButton(
                text=("🟢 CCPayment: فعال" if cfg.ccpayment_enabled else "🔴 CCPayment: غیرفعال"),
                callback_data=f"{TOGGLE_PREFIX}ccpayment",
            ),
        ],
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
        [
            InlineKeyboardButton(
                text=("🟢 تیکت پشتیبانی: فعال (لمس برای غیرفعال‌سازی)" if tickets_enabled
                      else "🔴 تیکت پشتیبانی: غیرفعال (لمس برای فعال‌سازی)"),
                callback_data=f"{TOGGLE_PREFIX}tickets",
            )
        ],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_bot_financial_report(period_key: str = "30d") -> CatalogMenu:
    allowed_keys = {k for k, _ in _BOT_REPORT_PERIODS}
    selected_key = period_key if period_key in allowed_keys else "30d"
    window = resolve_report_window(period=selected_key)
    rep = build_financial_dashboard_report(window)

    gw_map = {row.provider: row for row in rep.gateway_inflows}
    zibal = gw_map["zibal"]
    zarinpal = gw_map["zarinpal"]
    c2c = gw_map.get("card_to_card")
    stars = gw_map["telegram_stars"]
    cryptobot = gw_map.get("cryptobot")
    ccpayment = gw_map.get("ccpayment")

    title = f"📊 گزارش مالی فروشگاه · {window.label}"
    sales_lines = [
        "🧾 فروش سفارش‌ها:",
        f"• سفارش‌های قطعی · {_number(rep.confirmed_orders_count)} مورد",
        f"• ارزش ناخالص تومانی · {_number(rep.gross_catalog_sales_toman)} {TOMAN_UNIT}",
        f"• تخفیف اعمال‌شده · {_number(rep.total_discount_toman)} {TOMAN_UNIT}",
        f"• فروش نهایی تومانی · {_number(rep.billed_order_sales_toman)} {TOMAN_UNIT}",
        f"• فروش نهایی دلاری · {format_usd_cents(rep.billed_order_sales_usd_cents)} ({_number(rep.confirmed_usd_orders_count)} سفارش)",
    ]
    if rep.refunded_sales_toman > 0:
        sales_lines.append(f"• مبالغ بازگشتی · {_number(rep.refunded_sales_toman)} {TOMAN_UNIT}")

    inflow_lines = [
        "🏦 ورودی واقعی درگاه‌ها (سفارش + شارژ کیف‌پول):",
        f"• زیبال · {_number(zibal.total_toman)} {TOMAN_UNIT} ({_number(zibal.total_count)} تراکنش)",
        f"• زرین‌پال · {_number(zarinpal.total_toman)} {TOMAN_UNIT} ({_number(zarinpal.total_count)} تراکنش)",
        *(
            [f"• کارت‌به‌کارت · {_number(c2c.total_toman)} {TOMAN_UNIT} ({_number(c2c.total_count)} تراکنش)"]
            if c2c is not None
            else []
        ),
        f"• تلگرام استارز · {_number(stars.native_total)} ⭐ ({_number(stars.total_count)} تراکنش)",
        *(
            [f"• کریپتوبات (@CryptoBot) · ${cryptobot.native_total} ({_number(cryptobot.total_count)} تراکنش)"]
            if cryptobot is not None
            else []
        ),
        *(
            [f"• درگاه CCPayment · ${ccpayment.native_total} ({_number(ccpayment.total_count)} تراکنش)"]
            if ccpayment is not None
            else []
        ),
        f"• جمع کل تومانی آنلاین · {_number(rep.total_external_toman_inflow)} {TOMAN_UNIT}",
        f"• جمع کل ورودی کریپتو · {format_usd_cents(rep.total_external_usd_inflow_cents)}",
    ]

    wallet_lines = [
        "👛 وضعیت دو کیف‌پول مستقل (تومانی و دلاری):",
        f"• شارژ درگاهی تومانی در بازه · {_number(rep.period_gateway_topups_toman)} {TOMAN_UNIT} ({_number(rep.period_gateway_topups_count)} مورد)",
        f"• خرید با کیف‌پول تومانی در بازه · {_number(rep.period_wallet_purchases_toman)} {TOMAN_UNIT} ({_number(rep.period_wallet_purchases_count)} سفارش)",
        f"• ماندهٔ کل کیف‌پول تومانی مشتریان · {_number(rep.wallet_liability_toman)} {TOMAN_UNIT} ({_number(rep.positive_wallet_customers_count)} کاربر)",
        f"• ماندهٔ کل کیف‌پول دلاری مشتریان · {format_usd_cents(rep.wallet_liability_usd_cents)} ({_number(rep.positive_usd_wallet_customers_count)} کاربر)",
    ]

    sections = ["\n".join(sales_lines), "\n".join(inflow_lines), "\n".join(wallet_lines)]

    if rep.top_plans:
        top_lines = ["🏆 پرفروش‌ترین پلن‌ها:"]
        for idx, item in enumerate(rep.top_plans[:3], start=1):
            label = _shorten(f"{item.product_name} ({item.plan_name})", 42)
            top_lines.append(
                f"{_number(idx)}. {label} · {_number(item.orders_count)} فروش ({_number(item.net_sales_toman)} {TOMAN_UNIT})"
            )
        sections.append("\n".join(top_lines))

    review_total = rep.review_orders_count + rep.review_attempts_count + rep.review_topups_count
    audit_line = (
        f"⚠️ بررسی مالی · {_number(review_total)} مورد | "
        f"تحویل عقب‌افتاده · {_number(rep.delayed_deliveries_count)} | "
        f"کم‌موجودی · {_number(rep.low_stock_plans_count)}"
    )
    sections.append(audit_line)

    period_buttons = [
        InlineKeyboardButton(
            text=(f"✅ {lbl}" if k == selected_key else lbl),
            callback_data=f"{REPORT_PREFIX}{k}",
        )
        for k, lbl in _BOT_REPORT_PERIODS
    ]
    rows = [
        period_buttons,
        [InlineKeyboardButton(text="⚙️ تنظیمات درگاه‌ها و کیف‌پول", callback_data=OPEN_PANEL)],
        [_button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _clear_admin_subpanel_inputs(bot_id: int, chat_id: int, *, keep: str = "") -> None:
    if keep != "tickets":
        support_tickets.clear_pending_input(bot_id, chat_id)
    if keep != "alerts":
        admin_alerts.clear_pending_input(bot_id, chat_id)
    if keep != "joins":
        admin_joins.clear_pending_input(bot_id, chat_id)
    if keep != "loyalty":
        loyalty_bot.clear_pending_input(bot_id, chat_id)
    if keep != "broadcast":
        admin_broadcast.clear_pending_input(bot_id, chat_id)
    if keep != "manual":
        admin_manual_orders.clear_pending_input(bot_id, chat_id)
    if keep != "suppliers":
        admin_suppliers.clear_pending_input(bot_id, chat_id)
    if keep != "users_vip":
        admin_users_vip.clear_pending_input(bot_id, chat_id)
    if keep != "bulk":
        admin_bulk.clear_pending_input(bot_id, chat_id)
    if keep != "c2c":
        card_to_card_bot.clear_pending_admin_input(bot_id, chat_id)
    if keep != "stock_catalog":
        admin_stock_catalog.clear_pending_input(bot_id, chat_id)
    if keep != "phone_verif":
        phone_verification_bot.clear_pending_admin_phone_input(bot_id, chat_id)
    if keep != "renewals":
        renewals_bot.clear_pending_admin_renewal_input(bot_id, chat_id)
    if keep != "backup":
        admin_features.clear_pending_admin_backup_input(bot_id, chat_id)
    if keep != "security":
        admin_security.clear_pending_admin_security_input(bot_id, chat_id)
    if keep != "crypto":
        admin_crypto.clear_pending_admin_crypto_input(bot_id, chat_id)
    if keep != "faq":
        admin_faq.clear_pending_admin_faq_input(bot_id, chat_id)


def handle_bot_admin_callback(
    data: str,
    *,
    telegram_id: int,
    bot_id: int = 0,
    chat_id: int = 0,
    message_id: int = 0,
) -> CatalogMenu | None:
    if not is_authorized_bot_admin(telegram_id, scope=SCOPE_ANY_STAFF):
        return None
    if data == OPEN_PANEL:
        _clear_admin_subpanel_inputs(bot_id, chat_id)
        return render_bot_admin_panel(viewer_telegram_id=telegram_id)

    def _deny_menu() -> CatalogMenu:
        _clear_admin_subpanel_inputs(bot_id, chat_id)
        return render_bot_admin_panel(viewer_telegram_id=telegram_id, notice=ROLE_PERMISSION_DENIED_NOTICE)

    if data.startswith((admin_security.SEC_PREFIX, admin_security.OP_PREFIX)):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="security")
        return admin_security.handle_admin_security_or_operators_callback(
            data,
            viewer_telegram_id=telegram_id,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(admin_crypto.CRYPTO_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="crypto")
        return admin_crypto.handle_admin_crypto_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(admin_faq.FAQ_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="faq")
        return admin_faq.handle_admin_faq_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(REPORT_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id)
        return render_bot_financial_report(data[len(REPORT_PREFIX):])
    if data.startswith(admin_alerts.ALERTS_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="alerts")
        return admin_alerts.handle_admin_alerts_callback(
            data, bot_id=bot_id, chat_id=chat_id, message_id=message_id,
        )
    if data.startswith(admin_joins.JOINS_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="joins")
        return admin_joins.handle_admin_joins_callback(
            data, bot_id=bot_id, chat_id=chat_id, message_id=message_id,
        )
    if data.startswith(loyalty_bot.LOYALTY_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="loyalty")
        return loyalty_bot.handle_admin_loyalty_callback(
            data, bot_id=bot_id, chat_id=chat_id, message_id=message_id,
        )
    if data.startswith(admin_broadcast.BROADCAST_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="broadcast")
        menu, _started = admin_broadcast.handle_admin_broadcast_callback(
            data,
            telegram_id=telegram_id,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
        return menu
    if data.startswith(admin_manual_orders.MANUAL_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_MANUAL_FULFILL):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="manual")
        return admin_manual_orders.handle_admin_manual_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
            viewer_telegram_id=telegram_id,
        )
    if data.startswith(admin_bulk.BULK_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_STOCK):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="bulk")
        return admin_bulk.handle_admin_bulk_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(phone_verification_bot.ADMIN_PV_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="phone_verif")
        return phone_verification_bot.handle_admin_phone_verification_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(admin_stock_catalog.COUPON_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_COUPONS):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="stock_catalog")
        menu, _flush_waiters = admin_stock_catalog.handle_admin_stock_or_coupon_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
        return menu
    if data.startswith(admin_stock_catalog.STOCK_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_STOCK):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="stock_catalog")
        menu, _flush_waiters = admin_stock_catalog.handle_admin_stock_or_coupon_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
        return menu
    if data.startswith((admin_users_vip.VIP_ADMIN_PREFIX, admin_users_vip.USER_ADMIN_PREFIX)):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="users_vip")
        menu, _flush_notif = admin_users_vip.handle_admin_users_vip_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
        return menu
    if data.startswith(admin_suppliers.SUPPLIER_ADMIN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_STOCK):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="suppliers")
        menu, _flush_now = admin_suppliers.handle_admin_supplier_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
        return menu
    if data.startswith(admin_features.FEAT_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id)
        return admin_features.handle_admin_features_callback(data)
    if data.startswith(admin_features.BACKUP_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="backup")
        return admin_features.handle_admin_backup_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith(renewals_bot.ADMIN_REN_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="renewals")
        return renewals_bot.handle_admin_renewals_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
        )
    if data.startswith((
        support_tickets.ADMIN_LIST_PREFIX,
        support_tickets.ADMIN_VIEW_PREFIX,
        support_tickets.ADMIN_REPLY_PREFIX,
        support_tickets.ADMIN_CLOSE_PREFIX,
        support_tickets.ADMIN_REOPEN_PREFIX,
        support_tickets.ADMIN_WARRANTY_ASK_PREFIX,
        support_tickets.ADMIN_WARRANTY_TOGGLE_UNIT_PREFIX,
        support_tickets.ADMIN_WARRANTY_SELECT_ALL_PREFIX,
        support_tickets.ADMIN_WARRANTY_CONFIRM_PREFIX,
    )):
        if not has_bot_permission(telegram_id, SCOPE_TICKETS):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id, keep="tickets")
        return support_tickets.handle_admin_ticket_callback(
            data,
            bot_id=bot_id,
            chat_id=chat_id,
            message_id=message_id,
            actor_telegram_id=telegram_id,
        )
    if data.startswith(TOGGLE_PREFIX):
        if not has_bot_permission(telegram_id, SCOPE_SUPER):
            return _deny_menu()
        _clear_admin_subpanel_inputs(bot_id, chat_id)
        key = data[len(TOGGLE_PREFIX):]
        if key == "wallet":
            updated_storefront = toggle_store_credit_flag()
            state_word = "فعال شد 🟢" if updated_storefront.store_credit_enabled else "غیرفعال شد 🔴"
            return render_bot_admin_panel(viewer_telegram_id=telegram_id, notice=f"✅ کیف‌پول فروشگاه {state_word}")
        if key == "tickets":
            updated_storefront = toggle_support_tickets_flag()
            state_word = "فعال شد 🟢" if updated_storefront.support_tickets_enabled else "غیرفعال شد 🔴"
            return render_bot_admin_panel(viewer_telegram_id=telegram_id, notice=f"✅ سیستم تیکت پشتیبانی {state_word}")
        target = _TOGGLE_MAP.get(key)
        if target is None:
            return render_bot_admin_panel(viewer_telegram_id=telegram_id)
        field_name, label = target
        updated = toggle_gateway_flag(field_name)
        now_enabled = getattr(updated, field_name)
        state_word = "فعال شد 🟢" if now_enabled else "غیرفعال شد 🔴"
        return render_bot_admin_panel(viewer_telegram_id=telegram_id, notice=f"✅ {label} {state_word}")
    return render_bot_admin_panel(viewer_telegram_id=telegram_id)
