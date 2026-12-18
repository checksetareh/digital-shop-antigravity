"""In-bot Telegram admin controls (/joins & /admin) for managing required join channels and groups."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError

from catalog.models import RequiredJoinTarget
from catalog.selectors import get_storefront_config
from catalog.services import (
    create_join_target_from_input,
    delete_archived_join_target,
    set_forced_join_message,
    toggle_forced_join_flag,
    toggle_single_join_target,
)
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _message, _number, _shorten, _text_length


JOINS_PREFIX = "catalog:adm:jn:"
OPEN_JOINS = JOINS_PREFIX + "open"
TOGGLE_MASTER = JOINS_PREFIX + "master"
ADD_CHANNEL = JOINS_PREFIX + "add:ch"
ADD_GROUP = JOINS_PREFIX + "add:gr"
EDIT_MESSAGE = JOINS_PREFIX + "msg"
DIAGNOSE = JOINS_PREFIX + "diag"
TOGGLE_ITEM_PREFIX = JOINS_PREFIX + "tg:"
DELETE_ITEM_PREFIX = JOINS_PREFIX + "rm:"

INPUT_TTL = 3600
MAX_INLINE_TARGETS = 18


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-joins:input:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def render_admin_joins_panel(*, notice: str = "") -> CatalogMenu:
    cfg = get_storefront_config()
    targets = list(RequiredJoinTarget.objects.order_by(*RequiredJoinTarget._meta.ordering))
    active_targets = [t for t in targets if t.is_active]
    active_channels = sum(1 for t in active_targets if t.kind == RequiredJoinTarget.Kind.CHANNEL)
    active_groups = sum(1 for t in active_targets if t.kind == RequiredJoinTarget.Kind.GROUP)

    title = "🔒 مدیریت عضویت اجباری کانال و گروه"
    master_txt = "🟢 فعال" if cfg.forced_join_enabled else "🔴 غیرفعال"
    count_txt = (
        f"{_number(len(active_targets))} مورد فعال "
        f"({_number(active_channels)} کانال، {_number(active_groups)} گروه)"
    )

    lines = [
        f"وضعیت کلید اصلی · {master_txt}",
        f"تعداد مقاصد عضویت اجباری · {count_txt}",
    ]
    if targets:
        lines.append("\n📋 فهرست کانال‌ها و گروه‌ها:")
        for idx, t in enumerate(targets[:MAX_INLINE_TARGETS], start=1):
            icon = "📢" if t.kind == RequiredJoinTarget.Kind.CHANNEL else "👥"
            st = "🟢 فعال" if t.is_active else "🔴 بایگانی"
            lines.append(f"{_number(idx)}. {icon} {t.title} ({t.chat_reference}) · {st}")
        if len(targets) > MAX_INLINE_TARGETS:
            lines.append(f"… و {_number(len(targets) - MAX_INLINE_TARGETS)} مورد دیگر در پنل وب Django")
    else:
        lines.append("\n⚪ هنوز هیچ کانال یا گروهی ثبت نشده است. از دکمه‌های زیر اضافه کنید.")

    guide = (
        "💡 نکته مهم: ربات باید در کانال‌ها و گروه‌های ثبت‌شده «ادمین» باشد تا تلگرام اجازهٔ بررسی خودکار عضویت کاربران را بدهد."
    )

    rows = [
        [
            InlineKeyboardButton(
                text=(
                    "🟢 کلید اصلی عضویت اجباری: فعال (لمس برای خاموش‌کردن)"
                    if cfg.forced_join_enabled
                    else "🔴 کلید اصلی عضویت اجباری: غیرفعال (لمس برای روشن‌کردن)"
                ),
                callback_data=TOGGLE_MASTER,
            )
        ],
        [
            InlineKeyboardButton(text="➕ افزودن کانال جدید", callback_data=ADD_CHANNEL),
            InlineKeyboardButton(text="➕ افزودن گروه جدید", callback_data=ADD_GROUP),
        ],
    ]

    for t in targets[:MAX_INLINE_TARGETS]:
        icon = "📢" if t.kind == RequiredJoinTarget.Kind.CHANNEL else "👥"
        short_title = _shorten(t.title, 24)
        if t.is_active:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🟢 {icon} {short_title} (لمس برای بایگانی)",
                        callback_data=f"{TOGGLE_ITEM_PREFIX}{t.pk}",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🔴 {icon} {short_title} (فعال‌سازی)",
                        callback_data=f"{TOGGLE_ITEM_PREFIX}{t.pk}",
                    ),
                    InlineKeyboardButton(
                        text="🗑️ حذف دائم",
                        callback_data=f"{DELETE_ITEM_PREFIX}{t.pk}",
                    ),
                ]
            )

    rows.append(
        [
            InlineKeyboardButton(text="✍️ متن پیام عضویت", callback_data=EDIT_MESSAGE),
            InlineKeyboardButton(text="🩺 بررسی دسترسی ربات", callback_data=DIAGNOSE),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ]
    )

    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, notice, "\n".join(lines), guide),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_prompt(*, title: str, prompt: str, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=OPEN_JOINS), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _add_target_prompt_text(kind: str) -> tuple[str, str]:
    is_channel = kind == RequiredJoinTarget.Kind.CHANNEL
    noun = "کانال" if is_channel else "گروه"
    sample_user = "@MyShopChannel" if is_channel else "@MyShopGroup"
    title = f"➕ افزودن {noun} عضویت اجباری"
    prompt = (
        f"مشخصات {noun} تلگرام را در یک تا سه خط ارسال کنید:\n\n"
        f"🔹 روش سریع برای {noun} عمومی (۲ خط یا حتی فقط آیدی):\n"
        f"عنوان دکمه (مثلاً: {noun} رسمی فروشگاه)\n"
        f"{sample_user}\n\n"
        f"🔹 برای {noun} خصوصی (۳ خط شامل عنوان، شناسه عددی منفی و لینک دعوت):\n"
        f"{noun} ویژه مشتریان\n"
        f"-1001234567890\n"
        f"https://t.me/+AbCdEfGh123\n\n"
        f"⚠️ فراموش نکنید ربات را در {noun} ادمین کنید."
    )
    return title, prompt


def handle_admin_joins_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
) -> CatalogMenu:
    if data == OPEN_JOINS:
        clear_pending_input(bot_id, chat_id)
        return render_admin_joins_panel()

    if data == TOGGLE_MASTER:
        clear_pending_input(bot_id, chat_id)
        updated = toggle_forced_join_flag()
        state_word = "فعال شد 🟢" if updated.forced_join_enabled else "غیرفعال شد 🔴"
        return render_admin_joins_panel(notice=f"✅ کلید اصلی عضویت اجباری {state_word}")

    if data in (ADD_CHANNEL, ADD_GROUP):
        kind = RequiredJoinTarget.Kind.CHANNEL if data == ADD_CHANNEL else RequiredJoinTarget.Kind.GROUP
        cache.set(pending_input_key(bot_id, chat_id), (f"add:{kind}", message_id), INPUT_TTL)
        title, prompt = _add_target_prompt_text(kind)
        return _render_prompt(title=title, prompt=prompt)

    if data == EDIT_MESSAGE:
        cfg = get_storefront_config()
        cache.set(pending_input_key(bot_id, chat_id), ("message", message_id), INPUT_TTL)
        return _render_prompt(
            title="✍️ ویرایش متن پیام عضویت اجباری",
            prompt=(
                f"متن فعلی:\n{cfg.forced_join_message}\n\n"
                "متن جدید مورد نظر خود را ارسال کنید (یا برای بازگشت به متن پیش‌فرض، کاراکتر «-» یا کلمهٔ «پیش‌فرض» را بفرستید):"
            ),
        )

    if data.startswith(TOGGLE_ITEM_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(TOGGLE_ITEM_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_admin_joins_panel()
        try:
            updated = toggle_single_join_target(int(raw_id))
            state_word = "فعال شد 🟢" if updated.is_active else "بایگانی (غیرفعال) شد 🔴"
            return render_admin_joins_panel(notice=f"✅ «{updated.title}» {state_word}")
        except ValidationError as exc:
            return render_admin_joins_panel(notice=f"⚠️ {' '.join(exc.messages)}")

    if data.startswith(DELETE_ITEM_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(DELETE_ITEM_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_admin_joins_panel()
        try:
            deleted_title = delete_archived_join_target(int(raw_id))
            return render_admin_joins_panel(notice=f"🗑️ «{deleted_title}» برای همیشه حذف شد.")
        except ValidationError as exc:
            return render_admin_joins_panel(notice=f"⚠️ {' '.join(exc.messages)}")

    return render_admin_joins_panel()


def apply_typed_admin_join_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> CatalogMenu:
    mode, _target_msg_id = pending_state

    if mode in (f"add:{RequiredJoinTarget.Kind.CHANNEL}", f"add:{RequiredJoinTarget.Kind.GROUP}"):
        kind = mode.split(":", 1)[1]
        try:
            created = create_join_target_from_input(raw_text, kind=kind)
        except ValidationError as exc:
            title, prompt = _add_target_prompt_text(kind)
            return _render_prompt(title=title, prompt=prompt, error_notice=" ".join(exc.messages))
        clear_pending_input(bot_id, chat_id)
        noun = "کانال" if kind == RequiredJoinTarget.Kind.CHANNEL else "گروه"
        return render_admin_joins_panel(
            notice=f"✅ {noun} «{created.title}» ({created.chat_reference}) با موفقیت اضافه و فعال شد."
        )

    if mode == "message":
        try:
            updated = set_forced_join_message(raw_text)
        except ValidationError as exc:
            return _render_prompt(
                title="✍️ ویرایش متن پیام عضویت اجباری",
                prompt="متن معتبری (حداکثر ۱٬۰۰۰ نویسه) ارسال کنید:",
                error_notice=" ".join(exc.messages),
            )
        clear_pending_input(bot_id, chat_id)
        note = "✅ متن پیام عضویت اجباری ذخیره شد." if updated.forced_join_message else "✅ متن پیام به حالت پیش‌فرض بازنشانی شد."
        return render_admin_joins_panel(notice=note)

    clear_pending_input(bot_id, chat_id)
    return render_admin_joins_panel()
