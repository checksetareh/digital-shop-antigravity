"""Mandatory channel & group subscription gate for the Telegram bot."""

import asyncio
from dataclasses import dataclass
import re

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.db import connections

from catalog.models import RequiredJoinTarget
from catalog.selectors import ActiveForcedJoinRules, ForcedJoinTargetItem, get_active_forced_join_rules
from config.operations import logger
from .catalog import CatalogMenu, _message, _text_length


JOIN_PREFIX = "catalog:join:"
CHECK_PREFIX = JOIN_PREFIX + "ok:"
PRIVATE_JOIN_NOTICE = "بررسی عضویت را در گفت‌وگوی خصوصی خودتان با ربات انجام دهید."
STILL_NOT_JOINED_ALERT = "⚠️ هنوز در همهٔ کانال‌ها و گروه‌های الزامی عضو نشده‌اید."
JOIN_CONFIRMED_TOAST = "✅ عضویت شما تأیید شد. خوش آمدید!"
REJOIN_REQUIRED_ALERT = "⚠️ برای ادامهٔ استفاده از ربات، ابتدا در کانال‌ها و گروه‌های الزامی عضو شوید."

_RESUME_KEYS = frozenset({"home", "wallet", "support", "invite"})
_DEEP_RESUME_RE = re.compile(r"^(prod|plan|cat):[1-9][0-9]{0,12}$")


def _is_valid_resume_key(key: str) -> bool:
    return key in _RESUME_KEYS or bool(_DEEP_RESUME_RE.fullmatch(key or ""))


@dataclass(frozen=True, slots=True)
class TargetJoinStatus:
    target: ForcedJoinTargetItem
    joined: bool
    verify_error: bool = False


@dataclass(frozen=True, slots=True)
class ForcedJoinEvaluation:
    passed: bool
    prompt_message: str
    statuses: tuple[TargetJoinStatus, ...]


def _load_active_rules_sync() -> ActiveForcedJoinRules:
    try:
        return get_active_forced_join_rules()
    finally:
        connections.close_all()


def _is_chat_member_joined(member) -> bool:
    status = getattr(member, "status", "")
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


async def _check_single_target(bot: Bot, target: ForcedJoinTargetItem, user_id: int) -> TargetJoinStatus:
    try:
        member = await bot.get_chat_member(chat_id=target.telegram_chat_id, user_id=user_id)
        return TargetJoinStatus(target=target, joined=_is_chat_member_joined(member), verify_error=False)
    except (TelegramAPIError, Exception) as exc:
        logger.warning(
            "event=bot.forced_join outcome=verify_failed target_id=%s error_type=%s",
            target.pk,
            type(exc).__name__,
        )
        return TargetJoinStatus(target=target, joined=False, verify_error=True)


async def evaluate_user_forced_join(bot: Bot, user_id: int) -> ForcedJoinEvaluation:
    rules = await asyncio.to_thread(_load_active_rules_sync)
    if not rules.targets:
        return ForcedJoinEvaluation(passed=True, prompt_message=rules.prompt_message, statuses=())
    results = await asyncio.gather(*(_check_single_target(bot, t, user_id) for t in rules.targets))
    statuses = tuple(results)
    return ForcedJoinEvaluation(
        passed=all(item.joined for item in statuses),
        prompt_message=rules.prompt_message,
        statuses=statuses,
    )


def parse_resume_key(callback_data: str) -> str:
    if not callback_data.startswith(CHECK_PREFIX):
        return "home"
    key = callback_data[len(CHECK_PREFIX):].strip()
    return key if _is_valid_resume_key(key) else "home"


def render_forced_join_gate(
    evaluation: ForcedJoinEvaluation,
    *,
    resume_key: str = "home",
    is_admin: bool = False,
) -> CatalogMenu:
    title = "🔒 عضویت الزامی پیش از استفاده از ربات"
    safe_resume = resume_key if _is_valid_resume_key(resume_key) else "home"

    checklist_lines = []
    rows = []
    has_verify_error = False

    for item in evaluation.statuses:
        is_channel = item.target.kind == RequiredJoinTarget.Kind.CHANNEL
        noun = "کانال" if is_channel else "گروه"
        icon = "📢" if is_channel else "👥"
        if item.joined:
            checklist_lines.append(f"✅ {noun} · {item.target.title} (عضو شدید)")
        else:
            checklist_lines.append(f"❌ {noun} · {item.target.title}")
            rows.append(
                [InlineKeyboardButton(text=f"{icon} عضویت در {item.target.title}", url=item.target.join_url)]
            )
        if item.verify_error:
            has_verify_error = True

    rows.append(
        [
            InlineKeyboardButton(
                text="✅ عضو شدم / بررسی عضویت",
                callback_data=f"{CHECK_PREFIX}{safe_resume}",
            )
        ]
    )
    if is_admin:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚙️ مدیریت عضویت اجباری (ویژه مدیر)",
                    callback_data="catalog:adm:jn:open",
                )
            ]
        )

    sections = [evaluation.prompt_message, "\n".join(checklist_lines)]
    if is_admin and has_verify_error:
        sections.append(
            "⚠️ راهنمای مدیر: ربات نتوانست وضعیت عضویت برخی موارد بالا را استعلام کند؛ "
            "مطمئن شوید ربات در آن کانال یا گروه ادمین است."
        )

    text = _message(title, *sections)
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _load_all_active_targets_for_diag_sync() -> tuple[ForcedJoinTargetItem, ...]:
    try:
        return tuple(
            ForcedJoinTargetItem(
                pk=obj.pk,
                title=obj.title,
                kind=obj.kind,
                chat_reference=obj.chat_reference,
                join_url=obj.join_url,
            )
            for obj in RequiredJoinTarget.objects.active().order_by(*RequiredJoinTarget._meta.ordering)
        )
    finally:
        connections.close_all()


async def diagnose_bot_join_targets(bot: Bot) -> str:
    targets = await asyncio.to_thread(_load_all_active_targets_for_diag_sync)
    if not targets:
        return "ℹ️ هیچ کانال یا گروه فعالی برای بررسی دسترسی ربات وجود ندارد."

    lines = ["🩺 نتیجهٔ بررسی دسترسی ربات:"]
    for target in targets:
        try:
            me_member = await bot.get_chat_member(chat_id=target.telegram_chat_id, user_id=bot.id)
            status = getattr(me_member, "status", "")
            if status in ("administrator", "creator"):
                lines.append(f"• 🟢 {target.title} ({target.chat_reference}) · ربات ادمین است")
            elif status == "member" and target.kind == RequiredJoinTarget.Kind.GROUP:
                lines.append(f"• 🟢 {target.title} ({target.chat_reference}) · ربات عضو گروه است")
            else:
                lines.append(f"• 🟡 {target.title} ({target.chat_reference}) · ربات باید ادمین شود")
        except (TelegramAPIError, Exception):
            lines.append(
                f"• 🔴 {target.title} ({target.chat_reference}) · عدم دسترسی (ربات را در این کانال/گروه ادمین کنید)"
            )
    return "\n".join(lines)
