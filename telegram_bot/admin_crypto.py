"""In-bot Telegram Admin Hub (/crypto) for CCPayment, CryptoBot, live USD->Toman exchange rate, and Toman markup %."""

from decimal import Decimal
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections, transaction
from django.utils import formats, timezone
from django.views.decorators.debug import sensitive_variables

from catalog.models import TOMAN_UNIT
from orders.crypto_gateways import is_ccpayment_ready, is_cryptobot_ready
from orders.exchange_rates import (
    LIVE_RATE_CACHE_KEY,
    MAX_SANE_USD_TOMAN_RATE,
    MIN_SANE_USD_TOMAN_RATE,
    get_usd_exchange_rate_snapshot,
    refresh_live_usd_toman_rate,
)
from orders.gateways import get_gateway_runtime_config, toggle_gateway_flag
from orders.models import PaymentGatewaySettings
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


CRYPTO_ADMIN_PREFIX = "catalog:adm:cry:"
OPEN_CRYPTO_HUB = CRYPTO_ADMIN_PREFIX + "hub"
TOGGLE_CB = CRYPTO_ADMIN_PREFIX + "tcb"
TOGGLE_CCP = CRYPTO_ADMIN_PREFIX + "tccp"
MODE_CB = CRYPTO_ADMIN_PREFIX + "mcb"
MODE_CCP = CRYPTO_ADMIN_PREFIX + "mccp"
SWITCH_FX_SOURCE = CRYPTO_ADMIN_PREFIX + "fxs"
REFRESH_FX_NOW = CRYPTO_ADMIN_PREFIX + "fxr"
ASK_CB_TOKEN = CRYPTO_ADMIN_PREFIX + "acbt"
ASK_CB_ASSETS = CRYPTO_ADMIN_PREFIX + "acba"
ASK_CCP_KEYS = CRYPTO_ADMIN_PREFIX + "accp"
ASK_MANUAL_RATE = CRYPTO_ADMIN_PREFIX + "afxm"
ASK_RATE_PERCENT = CRYPTO_ADMIN_PREFIX + "afxp"

STATE_TTL = 3600
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def pending_admin_crypto_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-crypto:input:{bot_id}:{chat_id}"


def clear_pending_admin_crypto_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_admin_crypto_input_key(bot_id, chat_id))


def _render_prompt(title: str, prompt: str, *, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_CRYPTO_HUB)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_crypto_hub(*, notice: str = "") -> CatalogMenu:
    cfg = get_gateway_runtime_config()
    row = PaymentGatewaySettings.objects.filter(pk=1).first()
    fx = get_usd_exchange_rate_snapshot(allow_network=False)

    cb_ready = is_cryptobot_ready(cfg)
    ccp_ready = is_ccpayment_ready(cfg)
    cb_hint = (row.cryptobot_api_token_hint if row else "") or ("تنظیم‌شده در .env" if settings.CRYPTOBOT_API_TOKEN else "ثبت‌نشده")
    ccp_id = ((row.ccpayment_app_id if row else "") or settings.CCPAYMENT_APP_ID or "ثبت‌نشده")
    ccp_hint = (row.ccpayment_app_secret_hint if row else "") or ("تنظیم‌شده در .env" if settings.CCPAYMENT_APP_SECRET else "ثبت‌نشده")

    cb_state = "🟢 فعال" if (cfg.cryptobot_enabled and cb_ready) else (
        "🟡 روشن (نیازمند ثبت توکن API)" if cfg.cryptobot_enabled else "🔴 غیرفعال"
    )
    ccp_state = "🟢 فعال" if (cfg.ccpayment_enabled and ccp_ready) else (
        "🟡 روشن (نیازمند App ID و Secret)" if cfg.ccpayment_enabled else "🔴 غیرفعال"
    )
    cb_mode_lbl = "واقعی (Mainnet)" if cfg.cryptobot_mode == "live" else "آزمایشی (Testnet)"
    ccp_mode_lbl = "واقعی (Live)" if cfg.ccpayment_mode == "live" else "آزمایشی (Sandbox)"

    fx_src_lbl = (
        "📡 نرخ لحظه‌ای خودکار بازار (USDT به تومان)"
        if fx.source_mode == PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
        else "✍️ نرخ دستی ثابت پنل"
    )
    stamp = (
        f" (بروزرسانی: {formats.date_format(timezone.localtime(fx.updated_at), 'DATETIME_FORMAT')})"
        if fx.updated_at
        else ""
    )

    title = "🪙 مدیریت درگاه‌های کریپتو و نرخ دلار به تومان"
    lines = [
        "۱) درگاه تلگرام CryptoBot (@CryptoBot):",
        f"• وضعیت · {cb_state} ({cb_mode_lbl})",
        f"• توکن API · {cb_hint}",
        f"• ارزهای مجاز · {cfg.cryptobot_accepted_assets}",
        "",
        "۲) درگاه کریپتوی CCPayment (API v2):",
        f"• وضعیت · {ccp_state} ({ccp_mode_lbl})",
        f"• App ID · {ccp_id} | کلید Secret · {ccp_hint}",
        "",
        "۳) فرمول قیمت‌گذاری تومانی از قیمت پایهٔ دلاری محصولات:",
        f"• منبع نرخ ارز · {fx_src_lbl}{stamp}",
        f"• نرخ پایهٔ فعلی ۱ دلار · {_number(fx.base_rate_toman)} {TOMAN_UNIT}",
        f"• ضریب قیمت تومانی در پنل · {_number(fx.toman_price_rate_percent)}٪ نرخ دلار",
        f"• نرخ مؤثر هر ۱ دلار برای خرید تومانی · {_number(fx.effective_rate_toman)} {TOMAN_UNIT}",
        f"• نرخ دستی/پشتیبان ذخیره‌شده · {_number(cfg.usd_toman_manual_rate)} {TOMAN_UNIT}",
    ]

    rows = [
        [
            InlineKeyboardButton(
                text=("🟢 CryptoBot: فعال (لمس برای خاموش)" if cfg.cryptobot_enabled else "🔴 CryptoBot: غیرفعال (لمس برای روشن)"),
                callback_data=TOGGLE_CB,
            )
        ],
        [
            InlineKeyboardButton(text="🔑 ثبت توکن CryptoBot", callback_data=ASK_CB_TOKEN),
            InlineKeyboardButton(text=f"🌐 محیط: {cb_mode_lbl}", callback_data=MODE_CB),
        ],
        [
            InlineKeyboardButton(text="🪙 ویرایش ارزهای مجاز CryptoBot", callback_data=ASK_CB_ASSETS),
        ],
        [
            InlineKeyboardButton(
                text=("🟢 CCPayment: فعال (لمس برای خاموش)" if cfg.ccpayment_enabled else "🔴 CCPayment: غیرفعال (لمس برای روشن)"),
                callback_data=TOGGLE_CCP,
            )
        ],
        [
            InlineKeyboardButton(text="🔑 ثبت App ID و Secret", callback_data=ASK_CCP_KEYS),
            InlineKeyboardButton(text=f"🌐 محیط: {ccp_mode_lbl}", callback_data=MODE_CCP),
        ],
        [
            InlineKeyboardButton(
                text=(
                    "📡 منبع ارز: لحظه‌ای خودکار (تغییر به دستی)"
                    if fx.source_mode == PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
                    else "✍️ منبع ارز: دستی ثابت (تغییر به لحظه‌ای)"
                ),
                callback_data=SWITCH_FX_SOURCE,
            ),
            InlineKeyboardButton(text="🔄 استعلام نرخ زنده", callback_data=REFRESH_FX_NOW),
        ],
        [
            InlineKeyboardButton(
                text=f"📈 ضریب تومانی ({_number(fx.toman_price_rate_percent)}٪)",
                callback_data=ASK_RATE_PERCENT,
            ),
            InlineKeyboardButton(
                text=f"💵 نرخ دستی ({_number(cfg.usd_toman_manual_rate)} ت)",
                callback_data=ASK_MANUAL_RATE,
            ),
        ],
        [
            InlineKeyboardButton(text="↩️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, "\n".join(lines)), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


@transaction.atomic
def _toggle_gateway_mode(field_name: str) -> PaymentGatewaySettings:
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    cur = getattr(obj, field_name)
    new_mode = (
        PaymentGatewaySettings.GatewayMode.SANDBOX
        if cur == PaymentGatewaySettings.GatewayMode.LIVE
        else PaymentGatewaySettings.GatewayMode.LIVE
    )
    setattr(obj, field_name, new_mode)
    obj.save(update_fields=[field_name, "updated_at"])
    return obj


@transaction.atomic
def _switch_usd_rate_source() -> PaymentGatewaySettings:
    obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
    obj.usd_rate_source = (
        PaymentGatewaySettings.UsdRateSource.MANUAL
        if obj.usd_rate_source == PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
        else PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
    )
    obj.save(update_fields=["usd_rate_source", "updated_at"])
    return obj


def handle_admin_crypto_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_CRYPTO_HUB:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        return render_admin_crypto_hub()

    if data == TOGGLE_CB:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        updated = toggle_gateway_flag("cryptobot_enabled")
        word = "فعال شد 🟢" if updated.cryptobot_enabled else "غیرفعال شد 🔴"
        return render_admin_crypto_hub(notice=f"✅ درگاه CryptoBot تلگرام {word}")

    if data == TOGGLE_CCP:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        updated = toggle_gateway_flag("ccpayment_enabled")
        word = "فعال شد 🟢" if updated.ccpayment_enabled else "غیرفعال شد 🔴"
        return render_admin_crypto_hub(notice=f"✅ درگاه کریپتوی CCPayment {word}")

    if data == MODE_CB:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        updated = _toggle_gateway_mode("cryptobot_mode")
        lbl = "واقعی (Mainnet)" if updated.cryptobot_mode == "live" else "آزمایشی (Testnet)"
        return render_admin_crypto_hub(notice=f"✅ محیط CryptoBot روی «{lbl}» تنظیم شد.")

    if data == MODE_CCP:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        updated = _toggle_gateway_mode("ccpayment_mode")
        lbl = "واقعی (Live)" if updated.ccpayment_mode == "live" else "آزمایشی (Sandbox)"
        return render_admin_crypto_hub(notice=f"✅ محیط CCPayment روی «{lbl}» تنظیم شد.")

    if data == SWITCH_FX_SOURCE:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        updated = _switch_usd_rate_source()
        lbl = (
            "نرخ لحظه‌ای خودکار بازار"
            if updated.usd_rate_source == PaymentGatewaySettings.UsdRateSource.LIVE_AUTO
            else "نرخ دستی ثابت پنل"
        )
        return render_admin_crypto_hub(notice=f"✅ منبع نرخ دلار روی «{lbl}» قرار گرفت.")

    if data == REFRESH_FX_NOW:
        clear_pending_admin_crypto_input(bot_id, chat_id)
        fetched = refresh_live_usd_toman_rate(force_network=True)
        if fetched is not None:
            return render_admin_crypto_hub(
                notice=f"✅ نرخ لحظه‌ای دلار/تتر بروزرسانی شد: هر ۱ دلار = {_number(fetched)} {TOMAN_UNIT}."
            )
        return render_admin_crypto_hub(
            notice="⚠️ وب‌سرویس نرخ ارز در این لحظه پاسخ نداد؛ از نرخ کش‌شده/پشتیبان استفاده می‌شود."
        )

    if data == ASK_CB_TOKEN:
        cache.set(pending_admin_crypto_input_key(bot_id, chat_id), ("cb_token", message_id), STATE_TTL)
        return _render_prompt(
            "🔑 ثبت توکن Crypto Pay API (@CryptoBot)",
            "توکن دریافتی از بخش Crypto Pay در ربات @CryptoBot را ارسال کنید (به‌صورت رمزنگاری‌شده با کلید Fernet ذخیره می‌شود؛ برای پاک کردن، علامت - بفرستید):",
        )

    if data == ASK_CB_ASSETS:
        cache.set(pending_admin_crypto_input_key(bot_id, chat_id), ("cb_assets", message_id), STATE_TTL)
        return _render_prompt(
            "🪙 ویرایش ارزهای دیجیتال مجاز در CryptoBot",
            "نماد ارزهای مجاز را با کاما جدا کنید (نمونه: USDT,TON,BTC,ETH,LTC,TRX,USDC,BNB):",
        )

    if data == ASK_CCP_KEYS:
        cache.set(pending_admin_crypto_input_key(bot_id, chat_id), ("ccp_keys", message_id), STATE_TTL)
        return _render_prompt(
            "🔑 ثبت App ID و App Secret درگاه CCPayment",
            "مشخصات پنل مرچنت CCPayment را با جداکنندهٔ | در یک خط ارسال کنید:\n\n"
            "AppID | AppSecret\n\n"
            "(کلید محرمانه به‌صورت رمزنگاری‌شده در دیتابیس ذخیره می‌شود؛ برای پاک کردن کلیدها، علامت - بفرستید)",
        )

    if data == ASK_RATE_PERCENT:
        cache.set(pending_admin_crypto_input_key(bot_id, chat_id), ("rate_percent", message_id), STATE_TTL)
        return _render_prompt(
            "📈 تنظیم ضریب درصدی قیمت تومانی نسبت به دلار",
            "درصد مورد نظر بین ۵۰ تا ۵۰۰ را وارد کنید:\n"
            "• مثلاً 105 یعنی قیمت تومانی = ۱۰۵٪ نرخ لحظه‌ای دلار (۵٪ مزیت قیمتی برای پرداخت دلاری/کریپتو)\n"
            "• مثلاً 110 یعنی قیمت تومانی = ۱۱۰٪ نرخ لحظه‌ای دلار (۱۰٪ مزیت قیمتی برای پرداخت دلاری/کریپتو)\n"
            "• عدد 100 یعنی بدون اختلاف درصدی",
        )

    if data == ASK_MANUAL_RATE:
        cache.set(pending_admin_crypto_input_key(bot_id, chat_id), ("manual_rate", message_id), STATE_TTL)
        return _render_prompt(
            f"💵 تنظیم نرخ دستی / پشتیبان دلار به {TOMAN_UNIT}",
            f"نرخ ۱ دلار را به {TOMAN_UNIT} وارد کنید (مثلاً 92000):",
        )

    return render_admin_crypto_hub()


@sensitive_variables("raw_text")
def apply_typed_admin_crypto_input_sync(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id = pending_state
    text = (raw_text or "").strip()
    try:
        if mode == "cb_token":
            with transaction.atomic():
                obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
                if text in ("-", "حذف", "clear"):
                    obj.set_cryptobot_api_token("")
                    msg = "🗑️ توکن CryptoBot از دیتابیس پاک شد."
                else:
                    if ":" not in text or len(text) < 12:
                        return _render_prompt(
                            "🔑 ثبت توکن CryptoBot",
                            "توکن معتبر @CryptoBot (شامل دونقطه، مانند 12345:AA...) را وارد کنید:",
                            error_notice="فرمت توکن CryptoBot معتبر نیست.",
                        )
                    obj.set_cryptobot_api_token(text)
                    msg = f"✅ توکن CryptoBot به‌صورت رمزنگاری‌شده ذخیره شد ({obj.cryptobot_api_token_hint})."
                obj.save(
                    update_fields=[
                        "cryptobot_api_token_ciphertext",
                        "cryptobot_api_token_hint",
                        "updated_at",
                    ]
                )
            clear_pending_admin_crypto_input(bot_id, chat_id)
            return render_admin_crypto_hub(notice=msg)

        if mode == "cb_assets":
            cleaned_assets = ",".join(
                tok.strip().upper()
                for tok in text.replace("،", ",").split(",")
                if re.fullmatch(r"[A-Za-z0-9]{2,10}", tok.strip())
            )
            if not cleaned_assets:
                return _render_prompt(
                    "🪙 ویرایش ارزهای مجاز CryptoBot",
                    "حداقل یک نماد معتبر مانند USDT,TON,TRX وارد کنید:",
                    error_notice="لیست ارزهای واردشده معتبر نیست.",
                )
            with transaction.atomic():
                obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
                obj.cryptobot_accepted_assets = cleaned_assets[:160]
                obj.save(update_fields=["cryptobot_accepted_assets", "updated_at"])
            clear_pending_admin_crypto_input(bot_id, chat_id)
            return render_admin_crypto_hub(notice=f"✅ ارزهای مجاز CryptoBot ذخیره شد: {cleaned_assets[:160]}")

        if mode == "ccp_keys":
            with transaction.atomic():
                obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
                if text in ("-", "حذف", "clear"):
                    obj.ccpayment_app_id = ""
                    obj.set_ccpayment_app_secret("")
                    msg = "🗑️ مشخصات کلید CCPayment از دیتابیس پاک شد."
                else:
                    sep = "|" if "|" in text else "\n"
                    parts = [p.strip() for p in text.split(sep) if p.strip()]
                    if len(parts) != 2 or len(parts[0]) < 4 or len(parts[1]) < 8:
                        return _render_prompt(
                            "🔑 ثبت App ID و App Secret درگاه CCPayment",
                            "لطفاً دقیقاً به فرمت AppID | AppSecret ارسال کنید:",
                            error_notice="App ID یا App Secret معتبر نیست.",
                        )
                    obj.ccpayment_app_id = parts[0][:120]
                    obj.set_ccpayment_app_secret(parts[1])
                    msg = f"✅ کلیدهای CCPayment با موفقیت رمزنگاری و ذخیره شدند (App ID: {obj.ccpayment_app_id})."
                obj.save(
                    update_fields=[
                        "ccpayment_app_id",
                        "ccpayment_app_secret_ciphertext",
                        "ccpayment_app_secret_hint",
                        "updated_at",
                    ]
                )
            clear_pending_admin_crypto_input(bot_id, chat_id)
            return render_admin_crypto_hub(notice=msg)

        if mode == "rate_percent":
            norm = text.translate(_DIGIT_MAP).replace("%", "").replace("٪", "").replace(",", "").strip()
            if not norm.isdecimal() or not (50 <= int(norm) <= 500):
                return _render_prompt(
                    "📈 تنظیم ضریب درصدی قیمت تومانی",
                    "یک عدد صحیح بین ۵۰ تا ۵۰۰ (مثلاً 105 یا 110) وارد کنید:",
                    error_notice="درصد واردشده باید عددی بین ۵۰ تا ۵۰۰ باشد.",
                )
            pct = int(norm)
            with transaction.atomic():
                obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
                obj.toman_price_rate_percent = pct
                obj.full_clean()
                obj.save(update_fields=["toman_price_rate_percent", "updated_at"])
            clear_pending_admin_crypto_input(bot_id, chat_id)
            return render_admin_crypto_hub(notice=f"✅ ضریب محاسبهٔ قیمت تومانی روی {_number(pct)}٪ نرخ دلار تنظیم شد.")

        if mode == "manual_rate":
            norm = text.translate(_DIGIT_MAP)
            for ch in (",", "٬", "،", "_", " ", "تومان"):
                norm = norm.replace(ch, "")
            if not norm.isdecimal() or not (MIN_SANE_USD_TOMAN_RATE <= int(norm) <= MAX_SANE_USD_TOMAN_RATE):
                return _render_prompt(
                    f"💵 تنظیم نرخ دستی دلار به {TOMAN_UNIT}",
                    f"عددی بین {_number(MIN_SANE_USD_TOMAN_RATE)} تا {_number(MAX_SANE_USD_TOMAN_RATE)} وارد کنید:",
                    error_notice="نرخ دلار واردشده خارج از محدودهٔ مجاز است.",
                )
            rate_val = Decimal(int(norm))
            with transaction.atomic():
                obj, _ = PaymentGatewaySettings.objects.select_for_update().get_or_create(pk=1)
                obj.usd_toman_manual_rate = rate_val
                obj.full_clean()
                obj.save(update_fields=["usd_toman_manual_rate", "updated_at"])
            cache.delete(LIVE_RATE_CACHE_KEY)
            clear_pending_admin_crypto_input(bot_id, chat_id)
            return render_admin_crypto_hub(
                notice=f"✅ نرخ دستی/پشتیبان هر ۱ دلار روی {_number(rate_val)} {TOMAN_UNIT} ذخیره شد."
            )

        clear_pending_admin_crypto_input(bot_id, chat_id)
        return render_admin_crypto_hub()
    except ValidationError as exc:
        return _render_prompt("⚙️ تنظیمات کریپتو", "مقدار اصلاح‌شده را وارد کنید:", error_notice=" ".join(exc.messages))
    finally:
        connections.close_all()
