"""Customer referral invite hub (/invite) and in-bot admin loyalty panel (/loyalty & /admin)."""

from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError

from catalog.models import TOMAN_UNIT
from orders.loyalty import (
    get_customer_referral_stats,
    get_global_loyalty_stats,
    get_loyalty_runtime_config,
    switch_referral_reward_kind,
    toggle_loyalty_flag,
    update_loyalty_numeric_setting,
)
from orders.models import Customer, LoyaltyRewardSettings
from .catalog import ACCOUNT, CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _text_length


CUSTOMER_REF_OPEN = "catalog:ref:open"

LOYALTY_ADMIN_PREFIX = "catalog:adm:ly:"
OPEN_LOYALTY_ADMIN = LOYALTY_ADMIN_PREFIX + "open"
TOGGLE_PREFIX = LOYALTY_ADMIN_PREFIX + "tg:"
SWITCH_REF_KIND = LOYALTY_ADMIN_PREFIX + "kind"
ASK_FIELD_PREFIX = LOYALTY_ADMIN_PREFIX + "ask:"

INPUT_TTL = 3600

_TOGGLE_LABELS = {
    "ref": ("referral_enabled", "سیستم دعوت از دوستان"),
    "cb": ("cashback_enabled", "سیستم کش‌بک خرید"),
    "cb_wal": ("cashback_on_wallet_purchases", "تعلق کش‌بک به خرید با کیف‌پول"),
}

_ASK_FIELDS = {
    "ref_val": ("referral_reward_value", "🔢 تعیین مقدار پاداش معرف"),
    "ref_min": ("referral_min_order_toman", "🔢 تعیین حداقل مبلغ اولین خرید زیرمجموعه (تومان)"),
    "inv_gift": ("invitee_welcome_credit_toman", "🎀 تعیین هدیهٔ کیف‌پول فرد دعوت‌شده (تومان)"),
    "cb_pct": ("cashback_percent", "🔢 تعیین درصد کش‌بک خرید (۱ تا ۱۰۰)"),
}


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-loyalty:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def _format_referral_rule(cfg) -> str:
    if cfg.referral_reward_kind == LoyaltyRewardSettings.RewardKind.FIXED:
        return f"{_number(cfg.referral_reward_value)} {TOMAN_UNIT} ثابت بابت اولین خرید هر دوست"
    cap_txt = (
        f" (تا سقف {_number(cfg.referral_max_reward_toman)} {TOMAN_UNIT})"
        if cfg.referral_max_reward_toman
        else ""
    )
    return f"{_number(cfg.referral_reward_value)}٪ از مبلغ اولین خرید هر دوست{cap_txt}"


def render_customer_referral_hub(customer: Customer, *, bot_username: str = "") -> CatalogMenu:
    cfg = get_loyalty_runtime_config()
    title = "🎁 دعوت از دوستان و دریافت اعتبار کیف‌پول"

    if not cfg.referral_enabled and not cfg.cashback_enabled:
        body = "در حال حاضر طرح دعوت از دوستان و کش‌بک فعال نیست."
        rows = [[_button("👤 بازگشت به حساب من", ACCOUNT)], [_button(HOME_LABEL, HOME)]]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    stats = get_customer_referral_stats(customer)
    clean_bot_user = (bot_username or settings.TELEGRAM_BOT_USERNAME or "").strip().lstrip("@")

    sections: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []

    if cfg.referral_enabled:
        invite_link = (
            f"https://t.me/{clean_bot_user}?start=ref_{stats.referral_code}"
            if clean_bot_user
            else f"/start ref_{stats.referral_code}"
        )
        rule_lines = [
            f"✨ پاداش شما · {_format_referral_rule(cfg)}",
        ]
        if cfg.referral_min_order_toman > 0:
            rule_lines.append(f"• حداقل مبلغ خرید دوست · {_number(cfg.referral_min_order_toman)} {TOMAN_UNIT}")
        if cfg.invitee_welcome_credit_toman > 0:
            rule_lines.append(
                f"• هدیهٔ خوش‌آمد برای دوست دعوت‌شده پس از اولین خرید · {_number(cfg.invitee_welcome_credit_toman)} {TOMAN_UNIT}"
            )
        sections.append("\n".join(rule_lines))
        sections.append(f"🔗 لینک دعوت اختصاصی شما:\n{invite_link}")

        if clean_bot_user:
            share_text = "از طریق لینک دعوت من وارد فروشگاه شو و اشتراک‌های دیجیتال را با تحویل آنی تهیه کن:"
            share_url = f"https://t.me/share/url?url={quote(invite_link, safe='')}&text={quote(share_text, safe='')}"
            rows.append([InlineKeyboardButton(text="📤 اشتراک‌گذاری لینک دعوت با دوستان", url=share_url)])

    if cfg.cashback_enabled:
        cap_cb = f" (تا سقف {_number(cfg.cashback_max_toman)} {TOMAN_UNIT})" if cfg.cashback_max_toman else ""
        sections.append(
            f"💳 کش‌بک خریدهای خودتان · {_number(cfg.cashback_percent)}٪ از مبلغ خرید به کیف‌پول شما برمی‌گردد{cap_cb}"
        )

    stats_lines = [
        "📊 آمار پاداش‌های شما:",
        f"• افراد دعوت‌شده با لینک شما · {_number(stats.invited_count)} نفر",
        f"• دعوت‌های منجر به خرید · {_number(stats.rewarded_count)} نفر",
        f"• مجموع پاداش دریافتی از دعوت · {_number(stats.total_referral_earned_toman)} {TOMAN_UNIT}",
        f"• مجموع کش‌بک دریافتی از خریدها · {_number(stats.total_cashback_earned_toman)} {TOMAN_UNIT}",
    ]
    sections.append("\n".join(stats_lines))

    rows.extend([[_button("👤 بازگشت به حساب من", ACCOUNT)], [_button(HOME_LABEL, HOME)]])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_admin_loyalty_panel(*, notice: str = "") -> CatalogMenu:
    cfg = get_loyalty_runtime_config()
    gstats = get_global_loyalty_stats()
    title = "🎁 مدیریت دعوت از دوستان (Referral) و کش‌بک"

    ref_state = "🟢 فعال" if cfg.referral_enabled else "🔴 غیرفعال"
    cb_state = "🟢 فعال" if cfg.cashback_enabled else "🔴 غیرفعال"
    kind_label = (
        "درصدی از اولین خرید"
        if cfg.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT
        else f"مبلغ ثابت ({TOMAN_UNIT})"
    )
    val_unit = "٪" if cfg.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT else f" {TOMAN_UNIT}"

    summary = (
        f"📊 آمار کل فروشگاه:\n"
        f"• کاربران دعوت‌شده · {_number(gstats.total_referred_customers)} نفر "
        f"(منجر به خرید: {_number(gstats.total_rewarded_referrals)} نفر)\n"
        f"• کل پاداش دعوت واریزی · {_number(gstats.total_referral_paid_toman)} {TOMAN_UNIT}\n"
        f"• کل کش‌بک خرید واریزی · {_number(gstats.total_cashback_paid_toman)} {TOMAN_UNIT}\n\n"
        f"🤝 تنظیمات دعوت از دوستان · {ref_state}\n"
        f"• نوع پاداش معرف · {kind_label}\n"
        f"• مقدار پاداش معرف · {_number(cfg.referral_reward_value)}{val_unit}\n"
        f"• حداقل خرید زیرمجموعه · {_number(cfg.referral_min_order_toman)} {TOMAN_UNIT}\n"
        f"• هدیهٔ خوش‌آمد فرد دعوت‌شده · {_number(cfg.invitee_welcome_credit_toman)} {TOMAN_UNIT}\n\n"
        f"💳 تنظیمات کش‌بک خرید · {cb_state}\n"
        f"• درصد کش‌بک خرید · {_number(cfg.cashback_percent)}٪\n"
        f"• تعلق کش‌بک به خرید با کیف‌پول · {'🟢 بله' if cfg.cashback_on_wallet_purchases else '🔴 خیر (فقط درگاه/استارز)'}"
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 دعوت از دوستان: فعال (لمس برای خاموش‌کردن)"
                    if cfg.referral_enabled
                    else "🔴 دعوت از دوستان: غیرفعال (لمس برای روشن‌کردن)"
                ),
                callback_data=f"{TOGGLE_PREFIX}ref",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🔄 نوع پاداش: {'درصدی' if cfg.referral_reward_kind == 'percent' else 'مبلغ ثابت'}",
                callback_data=SWITCH_REF_KIND,
            ),
            InlineKeyboardButton(
                text=f"🔢 مقدار پاداش ({_number(cfg.referral_reward_value)}{val_unit})",
                callback_data=f"{ASK_FIELD_PREFIX}ref_val",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🔢 حداقل خرید ({_number(cfg.referral_min_order_toman)})",
                callback_data=f"{ASK_FIELD_PREFIX}ref_min",
            ),
            InlineKeyboardButton(
                text=f"🎀 هدیه دعوت‌شده ({_number(cfg.invitee_welcome_credit_toman)})",
                callback_data=f"{ASK_FIELD_PREFIX}inv_gift",
            ),
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🟢 کش‌بک خرید: فعال (لمس برای خاموش‌کردن)"
                    if cfg.cashback_enabled
                    else "🔴 کش‌بک خرید: غیرفعال (لمس برای روشن‌کردن)"
                ),
                callback_data=f"{TOGGLE_PREFIX}cb",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🔢 درصد کش‌بک ({_number(cfg.cashback_percent)}٪)",
                callback_data=f"{ASK_FIELD_PREFIX}cb_pct",
            ),
            InlineKeyboardButton(
                text=("🟢 کش‌بک روی کیف‌پول" if cfg.cashback_on_wallet_purchases else "🔴 بدون کش‌بک کیف‌پول"),
                callback_data=f"{TOGGLE_PREFIX}cb_wal",
            ),
        ],
        [
            InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, summary), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_prompt(*, title: str, prompt: str, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [
        [InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_LOYALTY_ADMIN), _button(HOME_LABEL, HOME)]
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _prompt_text_for_key(short_key: str) -> tuple[str, str]:
    cfg = get_loyalty_runtime_config()
    _, title = _ASK_FIELDS[short_key]
    if short_key == "ref_val":
        if cfg.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT:
            return title, "درصد پاداش معرف از اولین خرید دوست دعوت‌شده (عددی بین ۱ تا ۱۰۰) را وارد کنید:"
        return title, "مبلغ ثابت پاداش معرف به تومان (مثلاً ۲۵۰۰۰) را وارد کنید:"
    if short_key == "ref_min":
        return title, "حداقل مبلغ اولین خرید زیرمجموعه به تومان برای تعلق پاداش (مثلاً ۱۰۰۰ یا ۰) را وارد کنید:"
    if short_key == "inv_gift":
        return title, "مبلغ هدیهٔ خوش‌آمد به فرد دعوت‌شده پس از اولین خرید به تومان (برای غیرفعال‌بودن عدد ۰) را وارد کنید:"
    return title, "درصد کش‌بک خرید به کیف‌پول مشتری (عددی صحیح بین ۱ تا ۱۰۰) را وارد کنید:"


def handle_admin_loyalty_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_LOYALTY_ADMIN:
        clear_pending_input(bot_id, chat_id)
        return render_admin_loyalty_panel()

    if data.startswith(TOGGLE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        key = data[len(TOGGLE_PREFIX):]
        target = _TOGGLE_LABELS.get(key)
        if target is None:
            return render_admin_loyalty_panel()
        field_name, label = target
        updated = toggle_loyalty_flag(field_name)
        state_word = "فعال شد 🟢" if getattr(updated, field_name) else "غیرفعال شد 🔴"
        return render_admin_loyalty_panel(notice=f"✅ {label} {state_word}")

    if data == SWITCH_REF_KIND:
        clear_pending_input(bot_id, chat_id)
        updated = switch_referral_reward_kind()
        mode_lbl = (
            "درصدی"
            if updated.referral_reward_kind == LoyaltyRewardSettings.RewardKind.PERCENT
            else "مبلغ ثابت تومانی"
        )
        return render_admin_loyalty_panel(notice=f"✅ نوع پاداش معرف به «{mode_lbl}» تغییر یافت.")

    if data.startswith(ASK_FIELD_PREFIX):
        short_key = data[len(ASK_FIELD_PREFIX):]
        if short_key not in _ASK_FIELDS:
            return render_admin_loyalty_panel()
        cache.set(pending_input_key(bot_id, chat_id), (short_key, message_id), INPUT_TTL)
        title, prompt = _prompt_text_for_key(short_key)
        return _render_prompt(title=title, prompt=prompt)

    return render_admin_loyalty_panel()


def apply_typed_admin_loyalty_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    short_key, _target_msg_id = pending_state
    if short_key not in _ASK_FIELDS:
        clear_pending_input(bot_id, chat_id)
        return render_admin_loyalty_panel()

    field_name, _ = _ASK_FIELDS[short_key]
    try:
        update_loyalty_numeric_setting(field_name, raw_text)
    except ValidationError as exc:
        title, prompt = _prompt_text_for_key(short_key)
        return _render_prompt(title=title, prompt=prompt, error_notice=" ".join(exc.messages))

    clear_pending_input(bot_id, chat_id)
    return render_admin_loyalty_panel(notice="✅ مقدار جدید با موفقیت در دیتابیس ذخیره شد.")
