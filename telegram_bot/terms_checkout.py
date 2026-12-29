"""Optional per-product pre-purchase Account Terms acceptance checkbox on Telegram plan summaries."""

from __future__ import annotations

from dataclasses import replace
import hashlib

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, User
from django.core.cache import cache
from django.core.signing import b62_decode, b62_encode

from catalog import selectors
from catalog.models import ProductPlan
from .catalog import (
    CatalogMenu,
    HOME,
    MAX_OBJECT_ID,
    _message,
    _shorten,
    render_menu,
    render_zibal_notice,
)


PREFIX = "catalog:trm:"
ACCEPT_PREFIX = PREFIX + "ok:"
REVOKE_PREFIX = PREFIX + "un:"
PRIVATE_NOTICE = "تأیید قوانین خرید اکانت فقط در گفت‌وگوی خصوصی خودتان با ربات انجام می‌شود."
STALE_NOTICE = "این فرم منقضی شده است. لطفاً پلن مورد نظر را دوباره از ویترین باز کنید."
TERMS_TTL = 3600


def accepted_terms_key(bot_id: int, telegram_id: int, product_id: int) -> str:
    return f"store-terms:accepted:{bot_id}:{telegram_id}:{product_id}"


def summary_back_key(bot_id: int, telegram_id: int, message_id: int) -> str:
    return f"store-terms:back:{bot_id}:{telegram_id}:{message_id}"


def _terms_digest(terms_text: str) -> str:
    normalized = " ".join((terms_text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def has_accepted_product_terms(
    bot_id: int,
    telegram_id: int,
    *,
    product_id: int,
    terms_text: str,
) -> bool:
    cleaned = (terms_text or "").strip()
    if not cleaned or product_id <= 0:
        return True
    saved = cache.get(accepted_terms_key(bot_id, telegram_id, product_id))
    return isinstance(saved, str) and saved == _terms_digest(cleaned)


def has_accepted_terms_for_plan(bot_id: int, telegram_id: int, plan_id: int) -> bool:
    row = (
        ProductPlan.objects.filter(pk=plan_id)
        .values_list(
            "product_id",
            "product__require_terms_acceptance",
            "product__account_terms_text",
        )
        .first()
    )
    if row is None:
        return False
    product_id, req_terms, terms_text = row
    cleaned = (terms_text or "").strip()
    if not (req_terms and cleaned):
        return True
    return has_accepted_product_terms(
        bot_id,
        telegram_id,
        product_id=int(product_id),
        terms_text=cleaned,
    )


def clear_accepted_terms_for_plan(
    bot_id: int,
    telegram_id: int,
    plan_id: int,
    *,
    product_id: int | None = None,
) -> None:
    pid = product_id
    if not pid:
        pid = ProductPlan.objects.filter(pk=plan_id).values_list("product_id", flat=True).first()
    if pid:
        cache.delete(accepted_terms_key(bot_id, telegram_id, int(pid)))


def _parse_plan_id(data: str, prefix: str) -> int | None:
    if not data.startswith(prefix):
        return None
    token = data[len(prefix) :]
    if not token or len(token) > 11 or not token.isalnum():
        return None
    plan_id = b62_decode(token)
    return plan_id if 0 < plan_id <= MAX_OBJECT_ID else None


def decorate_summary_with_terms(
    menu: CatalogMenu,
    *,
    user: User,
    bot_id: int,
    message_id: int,
    summary_callback: str,
    flash_notice: str = "",
) -> tuple[CatalogMenu, bool]:
    """Gate payment buttons behind an interactive checkbox ONLY on products with `require_terms_acceptance=True`."""
    selection = menu.selection
    if selection is None or not selection.is_purchasable:
        return menu, False
    if selection.quoted_price is not None and selection.price != selection.quoted_price:
        return menu, False

    terms_text = (selection.account_terms_text or "").strip()
    if not (selection.require_terms_acceptance and terms_text):
        if flash_notice:
            return replace(menu, text=_message(menu.text, flash_notice)), True
        return menu, True

    cache.set(summary_back_key(bot_id, user.id, message_id), summary_callback, TERMS_TTL)
    accepted = has_accepted_product_terms(
        bot_id,
        user.id,
        product_id=selection.product_id,
        terms_text=terms_text,
    )
    plan_tok = b62_encode(selection.plan_id)
    terms_section = f"📜 قوانین مهم استفاده از اکانت:\n«{_shorten(terms_text, 420)}»"

    if not accepted:
        accept_btn = InlineKeyboardButton(
            text="⬜ قوانین استفاده از اکانت را خواندم و می‌پذیرم",
            callback_data=f"{ACCEPT_PREFIX}{plan_tok}",
        )
        rows = [[accept_btn], *menu.markup.inline_keyboard]
        extra = [
            s
            for s in (
                flash_notice,
                terms_section,
                "⚠️ برای نمایش درگاه‌های پرداخت، ابتدا قوانین بالا را مطالعه کرده و دکمهٔ تأیید زیر را لمس کنید.",
            )
            if s
        ]
        return (
            replace(
                menu,
                text=_message(menu.text, *extra),
                markup=InlineKeyboardMarkup(inline_keyboard=rows),
            ),
            False,
        )

    revoke_btn = InlineKeyboardButton(
        text="✅ قوانین اکانت پذیرفته شد (لمس برای لغو تأیید)",
        callback_data=f"{REVOKE_PREFIX}{plan_tok}",
    )
    existing_rows = list(menu.markup.inline_keyboard)
    if existing_rows:
        rows = [*existing_rows[:-1], [revoke_btn], existing_rows[-1]]
    else:
        rows = [[revoke_btn]]
    extra = [
        s
        for s in (
            flash_notice,
            terms_section,
            "✅ قوانین استفاده از اکانت تأیید شد؛ اکنون می‌توانید روش پرداخت را انتخاب کنید.",
        )
        if s
    ]
    return (
        replace(
            menu,
            text=_message(menu.text, *extra),
            markup=InlineKeyboardMarkup(inline_keyboard=rows),
        ),
        True,
    )


def handle_terms_callback(
    data: str,
    *,
    user: User,
    bot_id: int,
    message_id: int,
) -> tuple[CatalogMenu, str | None, str]:
    """Toggle pre-purchase terms checkbox and return `(base_menu, summary_callback, flash_notice)`."""
    saved_back = cache.get(summary_back_key(bot_id, user.id, message_id))
    accepting = data.startswith(ACCEPT_PREFIX)
    prefix = ACCEPT_PREFIX if accepting else REVOKE_PREFIX
    plan_id = _parse_plan_id(data, prefix)
    if plan_id is None:
        return render_zibal_notice(STALE_NOTICE, HOME), None, ""

    summary_cb = saved_back if isinstance(saved_back, str) and saved_back else f"catalog:plan:{plan_id}"
    plan = selectors.get_sellable_plans().filter(pk=plan_id).first()
    if plan is None:
        return render_zibal_notice("این پلن یا محصول آن اکنون در دسترس نیست.", HOME), None, ""

    terms_text = plan.product.effective_account_terms
    if accepting and plan.product.requires_pre_purchase_terms:
        cache.set(
            accepted_terms_key(bot_id, user.id, plan.product_id),
            _terms_digest(terms_text),
            TERMS_TTL,
        )
        flash = ""
    else:
        cache.delete(accepted_terms_key(bot_id, user.id, plan.product_id))
        flash = "تأیید قوانین لغو شد."

    base_menu = render_menu(summary_cb)
    return base_menu, summary_cb, flash
