"""In-bot Telegram admin wizard and campaign manager (/broadcast & /admin) for targeted broadcasts."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError

from catalog.models import Product
from catalog.validators import is_valid_https_url
from orders.broadcasts import (
    cancel_broadcast_campaign,
    count_broadcast_audience,
    create_and_optionally_start_campaign,
    get_audience_counts_overview,
    pause_broadcast_campaign,
    start_or_resume_broadcast_campaign,
)
from orders.models import BroadcastCampaign
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


BROADCAST_PREFIX = "catalog:adm:bc:"
OPEN_BROADCAST = BROADCAST_PREFIX + "open"
NEW_CAMPAIGN = BROADCAST_PREFIX + "new"
AUDIENCE_PREFIX = BROADCAST_PREFIX + "aud:"
PICK_PRODUCT_PREFIX = BROADCAST_PREFIX + "prd:"
BTN_NONE = BROADCAST_PREFIX + "btn:none"
BTN_STORE = BROADCAST_PREFIX + "btn:store"
BTN_ASK_URL = BROADCAST_PREFIX + "btn:url"
CONFIRM_SEND = BROADCAST_PREFIX + "send"
PAUSE_PREFIX = BROADCAST_PREFIX + "pau:"
RESUME_PREFIX = BROADCAST_PREFIX + "res:"
CANCEL_PREFIX = BROADCAST_PREFIX + "can:"

DRAFT_TTL = 3600


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-broadcast:input:{bot_id}:{chat_id}"


def draft_state_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-broadcast:draft:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def clear_all_state(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))
    cache.delete(draft_state_key(bot_id, chat_id))


def render_admin_broadcast_hub(*, notice: str = "") -> CatalogMenu:
    counts = get_audience_counts_overview()
    campaigns = list(BroadcastCampaign.objects.select_related("target_product").order_by("-pk")[:5])
    title = "📣 ارسال پیام و اطلاعیهٔ همگانی هدفمند"

    overview_lines = [
        "👥 آمار فعلی جوامع هدف:",
        f"• همهٔ کاربران ربات · {_number(counts[BroadcastCampaign.Audience.ALL])} نفر",
        f"• فقط خریداران واقعی · {_number(counts[BroadcastCampaign.Audience.BUYERS])} نفر",
        f"• کاربران بدون خرید · {_number(counts[BroadcastCampaign.Audience.NON_BUYERS])} نفر",
        f"• دارای موجودی کیف‌پول · {_number(counts[BroadcastCampaign.Audience.POSITIVE_WALLET])} نفر",
    ]
    sections = ["\n".join(overview_lines)]

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ ساخت و ارسال پیام همگانی جدید", callback_data=NEW_CAMPAIGN)],
    ]

    if campaigns:
        camp_lines = ["📋 آخرین کمپین‌های ثبت‌شده:"]
        for camp in campaigns:
            st_icon = {
                BroadcastCampaign.Status.DRAFT: "📝",
                BroadcastCampaign.Status.RUNNING: "🚀",
                BroadcastCampaign.Status.PAUSED: "⏸️",
                BroadcastCampaign.Status.COMPLETED: "✅",
                BroadcastCampaign.Status.CANCELLED: "✖️",
            }.get(camp.status, "•")
            camp_lines.append(
                f"{st_icon} #{_number(camp.pk)} {_shorten(camp.title, 26)} · {camp.get_status_display()} "
                f"(موفق: {_number(camp.sent_count)} / ناموفق: {_number(camp.failed_count)} از {_number(camp.total_recipients)})"
            )
            if camp.status == BroadcastCampaign.Status.RUNNING:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"⏸️ توقف کمپین #{_number(camp.pk)}",
                            callback_data=f"{PAUSE_PREFIX}{camp.pk}",
                        ),
                        InlineKeyboardButton(
                            text=f"✖️ لغو #{_number(camp.pk)}",
                            callback_data=f"{CANCEL_PREFIX}{camp.pk}",
                        ),
                    ]
                )
            elif camp.status in (BroadcastCampaign.Status.PAUSED, BroadcastCampaign.Status.DRAFT):
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"▶️ شروع/ادامه کمپین #{_number(camp.pk)}",
                            callback_data=f"{RESUME_PREFIX}{camp.pk}",
                        ),
                        InlineKeyboardButton(
                            text=f"✖️ لغو #{_number(camp.pk)}",
                            callback_data=f"{CANCEL_PREFIX}{camp.pk}",
                        ),
                    ]
                )
        sections.append("\n".join(camp_lines))

    rows.append(
        [
            InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ]
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_audience_picker() -> CatalogMenu:
    counts = get_audience_counts_overview()
    title = "🎯 گام ۱ از ۳ · انتخاب جامعهٔ هدف پیام همگانی"
    prompt = "پیام شما دقیقاً برای کدام دسته از کاربران ارسال شود؟"
    rows = [
        [
            InlineKeyboardButton(
                text=f"👥 همهٔ کاربران ربات ({_number(counts[BroadcastCampaign.Audience.ALL])} نفر)",
                callback_data=f"{AUDIENCE_PREFIX}all",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🛍️ فقط خریداران واقعی ({_number(counts[BroadcastCampaign.Audience.BUYERS])} نفر)",
                callback_data=f"{AUDIENCE_PREFIX}buyers",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🆕 کاربران بدون خرید ({_number(counts[BroadcastCampaign.Audience.NON_BUYERS])} نفر)",
                callback_data=f"{AUDIENCE_PREFIX}non_buyers",
            )
        ],
        [
            InlineKeyboardButton(
                text="📦 خریداران یک محصول خاص…",
                callback_data=f"{AUDIENCE_PREFIX}product_buyers",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"👛 دارای موجودی کیف‌پول ({_number(counts[BroadcastCampaign.Audience.POSITIVE_WALLET])} نفر)",
                callback_data=f"{AUDIENCE_PREFIX}positive_wallet",
            )
        ],
        [InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_BROADCAST), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, prompt), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_product_picker() -> CatalogMenu:
    products = list(Product.objects.order_by("sort_order", "pk")[:20])
    title = "📦 انتخاب محصول هدف"
    if not products:
        rows = [[InlineKeyboardButton(text="↩️ بازگشت", callback_data=NEW_CAMPAIGN), _button(HOME_LABEL, HOME)]]
        bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
        return CatalogMenu(_message(title, "هیچ محصولی ثبت نشده است."), InlineKeyboardMarkup(inline_keyboard=rows), [bold])

    rows = []
    for prod in products:
        cnt = count_broadcast_audience(
            audience=BroadcastCampaign.Audience.PRODUCT_BUYERS,
            target_product_id=prod.pk,
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📦 {_shorten(prod.name, 30)} ({_number(cnt)} خریدار)",
                    callback_data=f"{PICK_PRODUCT_PREFIX}{prod.pk}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data=NEW_CAMPAIGN), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, "محصولی که می‌خواهید فقط به خریداران آن پیام ارسال شود را انتخاب کنید:"),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_body_prompt(*, audience_label: str, recipient_count: int, error_notice: str = "") -> CatalogMenu:
    title = "✍️ گام ۲ از ۳ · نوشتن متن پیام همگانی"
    prompt = (
        f"جامعهٔ هدف · {audience_label} ({_number(recipient_count)} گیرنده)\n\n"
        f"متن کامل پیام یا اطلاعیهٔ خود را بنویسید و ارسال کنید (حداکثر ۳٬۸۰۰ نویسه):"
    )
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف", callback_data=OPEN_BROADCAST), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_button_picker() -> CatalogMenu:
    title = "🔘 گام ۳ از ۳ · افزودن دکمهٔ شیشه‌ای زیر پیام (اختیاری)"
    prompt = "آیا می‌خواهید زیر پیام ارسالی دکمهٔ شیشه‌ای قرار گیرد؟"
    rows = [
        [InlineKeyboardButton(text="🛍️ دکمهٔ «مشاهده محصولات فروشگاه»", callback_data=BTN_STORE)],
        [InlineKeyboardButton(text="🔗 دکمهٔ لینک دلخواه (وب یا کانال)", callback_data=BTN_ASK_URL)],
        [InlineKeyboardButton(text="⚪ بدون دکمه (فقط متن پیام)", callback_data=BTN_NONE)],
        [InlineKeyboardButton(text="↩️ انصراف", callback_data=OPEN_BROADCAST), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, prompt), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_url_button_prompt(*, error_notice: str = "") -> CatalogMenu:
    title = "🔗 تنظیم دکمهٔ لینک دلخواه"
    prompt = (
        "متن روی دکمه و لینک مقصد (با پیشوند https://) را در دو خط ارسال کنید:\n\n"
        "مشاهده آموزش\n"
        "https://t.me/YourChannel"
    )
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ بازگشت به انتخاب دکمه", callback_data=BTN_NONE), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _audience_label_and_count(draft: dict) -> tuple[str, int]:
    aud = draft["audience"]
    prod_id = draft.get("target_product_id")
    label = dict(BroadcastCampaign.Audience.choices).get(aud, aud)
    if aud == BroadcastCampaign.Audience.PRODUCT_BUYERS and draft.get("target_product_name"):
        label = f"{label} ({draft['target_product_name']})"
    cnt = count_broadcast_audience(audience=aud, target_product_id=prod_id)
    return label, cnt


def _render_preview(draft: dict) -> CatalogMenu:
    aud_label, cnt = _audience_label_and_count(draft)
    btn_kind = draft.get("button_kind", BroadcastCampaign.ButtonKind.NONE)
    if btn_kind == BroadcastCampaign.ButtonKind.STOREFRONT:
        btn_desc = f"🛍️ دکمهٔ ویترین ({draft.get('button_label')})"
    elif btn_kind == BroadcastCampaign.ButtonKind.URL:
        btn_desc = f"🔗 {draft.get('button_label')} -> {draft.get('button_url')}"
    else:
        btn_desc = "بدون دکمه"

    title = "👁️ پیش‌نمایش و تأیید نهایی ارسال همگانی"
    meta = (
        f"• جامعهٔ هدف · {aud_label}\n"
        f"• تعداد گیرندگان فعلی · {_number(cnt)} نفر\n"
        f"• دکمهٔ زیر پیام · {btn_desc}"
    )
    preview_box = f"─── متن پیام ───\n{draft['body']}\n──────────────"

    rows: list[list[InlineKeyboardButton]] = []
    if cnt > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🚀 تأیید نهایی و شروع ارسال به {_number(cnt)} نفر",
                    callback_data=CONFIRM_SEND,
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="✖️ انصراف", callback_data=OPEN_BROADCAST), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, meta, preview_box), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def handle_admin_broadcast_callback(
    data: str,
    *,
    telegram_id: int,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> tuple[CatalogMenu, bool]:
    """Return (CatalogMenu, started_campaign_now)."""
    if data == OPEN_BROADCAST:
        clear_all_state(bot_id, chat_id)
        return render_admin_broadcast_hub(), False

    if data == NEW_CAMPAIGN:
        clear_all_state(bot_id, chat_id)
        return _render_audience_picker(), False

    if data.startswith(AUDIENCE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        aud = data[len(AUDIENCE_PREFIX):]
        if aud not in dict(BroadcastCampaign.Audience.choices):
            return render_admin_broadcast_hub(), False
        if aud == BroadcastCampaign.Audience.PRODUCT_BUYERS:
            return _render_product_picker(), False
        draft = {"audience": aud, "target_product_id": None, "target_product_name": ""}
        cache.set(draft_state_key(bot_id, chat_id), draft, DRAFT_TTL)
        cache.set(pending_input_key(bot_id, chat_id), ("body", message_id), DRAFT_TTL)
        lbl, cnt = _audience_label_and_count(draft)
        return _render_body_prompt(audience_label=lbl, recipient_count=cnt), False

    if data.startswith(PICK_PRODUCT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(PICK_PRODUCT_PREFIX):]
        prod = Product.objects.filter(pk=int(raw_id)).first() if raw_id.isascii() and raw_id.isdecimal() else None
        if prod is None:
            return _render_product_picker(), False
        draft = {
            "audience": BroadcastCampaign.Audience.PRODUCT_BUYERS,
            "target_product_id": prod.pk,
            "target_product_name": prod.name,
        }
        cache.set(draft_state_key(bot_id, chat_id), draft, DRAFT_TTL)
        cache.set(pending_input_key(bot_id, chat_id), ("body", message_id), DRAFT_TTL)
        lbl, cnt = _audience_label_and_count(draft)
        return _render_body_prompt(audience_label=lbl, recipient_count=cnt), False

    if data in (BTN_NONE, BTN_STORE, BTN_ASK_URL):
        draft = cache.get(draft_state_key(bot_id, chat_id))
        if not draft or not draft.get("body"):
            clear_all_state(bot_id, chat_id)
            return render_admin_broadcast_hub(notice="⚠️ پیش‌نویس منقضی شده بود؛ دوباره بسازید."), False
        if data == BTN_ASK_URL:
            cache.set(pending_input_key(bot_id, chat_id), ("btn_url", message_id), DRAFT_TTL)
            return _render_url_button_prompt(), False
        clear_pending_input(bot_id, chat_id)
        if data == BTN_STORE:
            draft["button_kind"] = BroadcastCampaign.ButtonKind.STOREFRONT
            draft["button_label"] = "🛍️ مشاهده محصولات فروشگاه"
            draft["button_url"] = ""
        else:
            draft["button_kind"] = BroadcastCampaign.ButtonKind.NONE
            draft["button_label"] = ""
            draft["button_url"] = ""
        cache.set(draft_state_key(bot_id, chat_id), draft, DRAFT_TTL)
        return _render_preview(draft), False

    if data == CONFIRM_SEND:
        draft = cache.get(draft_state_key(bot_id, chat_id))
        clear_all_state(bot_id, chat_id)
        if not draft or not draft.get("body"):
            return render_admin_broadcast_hub(notice="⚠️ پیش‌نویس منقضی شده است."), False
        prod = (
            Product.objects.filter(pk=draft["target_product_id"]).first()
            if draft.get("target_product_id")
            else None
        )
        short_title = _shorten(" ".join(draft["body"].split()), 60) or "پیام همگانی تلگرام"
        try:
            camp = create_and_optionally_start_campaign(
                title=short_title,
                audience=draft["audience"],
                target_product=prod,
                body=draft["body"],
                button_kind=draft.get("button_kind", BroadcastCampaign.ButtonKind.NONE),
                button_label=draft.get("button_label", ""),
                button_url=draft.get("button_url", ""),
                created_by_telegram_id=telegram_id,
                start_immediately=True,
            )
            return (
                render_admin_broadcast_hub(
                    notice=f"🚀 کمپین #{_number(camp.pk)} برای {_number(camp.total_recipients)} کاربر در صف ارسال قرار گرفت."
                ),
                True,
            )
        except ValidationError as exc:
            return render_admin_broadcast_hub(notice=f"⚠️ {' '.join(exc.messages)}"), False

    for prefix, fn, msg_tpl, kick in (
        (PAUSE_PREFIX, pause_broadcast_campaign, "⏸️ کمپین #{num} متوقف شد.", False),
        (RESUME_PREFIX, start_or_resume_broadcast_campaign, "▶️ ارسال کمپین #{num} آغاز/ادامه یافت.", True),
        (CANCEL_PREFIX, cancel_broadcast_campaign, "✖️ کمپین #{num} لغو شد.", False),
    ):
        if data.startswith(prefix):
            clear_all_state(bot_id, chat_id)
            raw_id = data[len(prefix):]
            if not (raw_id.isascii() and raw_id.isdecimal()):
                return render_admin_broadcast_hub(), False
            try:
                camp = fn(int(raw_id))
                return render_admin_broadcast_hub(notice=msg_tpl.format(num=_number(camp.pk))), kick
            except (BroadcastCampaign.DoesNotExist, ValidationError) as exc:
                err_txt = " ".join(exc.messages) if isinstance(exc, ValidationError) else "کمپین یافت نشد."
                return render_admin_broadcast_hub(notice=f"⚠️ {err_txt}"), False

    return render_admin_broadcast_hub(), False


def apply_typed_admin_broadcast_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id = pending_state
    draft = cache.get(draft_state_key(bot_id, chat_id))
    if not draft:
        clear_all_state(bot_id, chat_id)
        return render_admin_broadcast_hub(notice="⚠️ پیش‌نویس منقضی شده بود؛ دوباره شروع کنید.")

    if mode == "body":
        body = (raw_text or "").strip()
        lbl, cnt = _audience_label_and_count(draft)
        if not body or len(body) > 3800:
            return _render_body_prompt(
                audience_label=lbl,
                recipient_count=cnt,
                error_notice="متن پیام باید بین ۱ تا ۳٬۸۰۰ نویسه باشد.",
            )
        draft["body"] = body
        cache.set(draft_state_key(bot_id, chat_id), draft, DRAFT_TTL)
        clear_pending_input(bot_id, chat_id)
        return _render_button_picker()

    if mode == "btn_url":
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if len(lines) < 2 and "|" in (raw_text or ""):
            lines = [part.strip() for part in raw_text.split("|", 1) if part.strip()]
        if len(lines) < 2:
            return _render_url_button_prompt(error_notice="عنوان دکمه و لینک https:// را در دو خط مجزا بفرستید.")
        btn_lbl, btn_url = lines[0], lines[1]
        if len(btn_lbl) > 80 or not is_valid_https_url(btn_url):
            return _render_url_button_prompt(
                error_notice="لینک دکمه باید با https:// آغاز شود و عنوان حداکثر ۸۰ نویسه باشد."
            )
        draft["button_kind"] = BroadcastCampaign.ButtonKind.URL
        draft["button_label"] = btn_lbl
        draft["button_url"] = btn_url
        cache.set(draft_state_key(bot_id, chat_id), draft, DRAFT_TTL)
        clear_pending_input(bot_id, chat_id)
        return _render_preview(draft)

    clear_all_state(bot_id, chat_id)
    return render_admin_broadcast_hub()
