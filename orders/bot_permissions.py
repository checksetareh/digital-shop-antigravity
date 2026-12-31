"""Granular role-based access control (RBAC) for in-bot Telegram admins and shift operators."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Customer
from .vip import active_banned_customers_q


ROLE_OWNER = "owner"
ROLE_FULL_ADMIN = Customer.BotAdminRole.FULL_ADMIN
ROLE_OPS_ALL = Customer.BotAdminRole.OPS_ALL
ROLE_SUPPORT_OP = Customer.BotAdminRole.SUPPORT_OP
ROLE_C2C_OP = Customer.BotAdminRole.C2C_OP
ROLE_STOCK_MGR = Customer.BotAdminRole.STOCK_MGR

SCOPE_ANY_STAFF = "any_staff"
SCOPE_OWNER = "owner"
SCOPE_SUPER = "super"
SCOPE_TICKETS = "tickets"
SCOPE_MANUAL_FULFILL = "manual_fulfill"
SCOPE_C2C_REVIEW = "c2c_review"
SCOPE_C2C_MANAGE_CARDS = "c2c_cards"
SCOPE_STOCK = "stock"
SCOPE_COUPONS = "coupons"

ROLE_LABELS: dict[str, str] = {
    ROLE_OWNER: "👑 مالک اصلی ربات (BOT_ADMIN_IDS)",
    ROLE_FULL_ADMIN: "👑 مدیر کامل ربات (همهٔ بخش‌ها)",
    ROLE_OPS_ALL: "👨‍💻 اپراتور کامل روزانه (تیکت + سفارش دستی + تأیید کارت‌به‌کارت)",
    ROLE_SUPPORT_OP: "🎧 پشتیبان تیکت، گارانتی و سفارش دستی",
    ROLE_C2C_OP: "💳 اپراتور تأیید رسیدهای کارت‌به‌کارت",
    ROLE_STOCK_MGR: "📦 مسئول انبار، محصولات و قیمت‌ها",
}

ROLE_SHORT_LABELS: dict[str, str] = {
    ROLE_OWNER: "👑 مالک اصلی",
    ROLE_FULL_ADMIN: "👑 مدیر کامل",
    ROLE_OPS_ALL: "👨‍💻 اپراتور روزانه (تیکت/دستی/کارت‌به‌کارت)",
    ROLE_SUPPORT_OP: "🎧 پشتیبان تیکت و تحویل دستی",
    ROLE_C2C_OP: "💳 اپراتور تأیید کارت‌به‌کارت",
    ROLE_STOCK_MGR: "📦 مسئول انبار و قیمت‌ها",
}

_SCOPE_ALLOWED_ROLES: dict[str, frozenset[str]] = {
    SCOPE_ANY_STAFF: frozenset(
        {ROLE_OWNER, ROLE_FULL_ADMIN, ROLE_OPS_ALL, ROLE_SUPPORT_OP, ROLE_C2C_OP, ROLE_STOCK_MGR}
    ),
    SCOPE_OWNER: frozenset({ROLE_OWNER}),
    SCOPE_SUPER: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN}),
    SCOPE_TICKETS: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN, ROLE_OPS_ALL, ROLE_SUPPORT_OP}),
    SCOPE_MANUAL_FULFILL: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN, ROLE_OPS_ALL, ROLE_SUPPORT_OP}),
    SCOPE_C2C_REVIEW: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN, ROLE_OPS_ALL, ROLE_C2C_OP}),
    SCOPE_C2C_MANAGE_CARDS: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN}),
    SCOPE_STOCK: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN, ROLE_STOCK_MGR}),
    SCOPE_COUPONS: frozenset({ROLE_OWNER, ROLE_FULL_ADMIN}),
}

ROLE_PERMISSION_DENIED_NOTICE = "⛔ نقش کاربری شما مجوز دسترسی به این بخش مدیریتی را ندارد."


def resolve_bot_staff_role(
    telegram_id: int | None,
    *,
    customer: Customer | None = None,
) -> str | None:
    """Return effective bot staff role key ('owner', 'full_admin', 'ops_all', ...) or None."""
    if type(telegram_id) is not int or telegram_id <= 0:
        return None
    if telegram_id in settings.BOT_ADMIN_IDS:
        return ROLE_OWNER

    target = customer if (customer is not None and customer.telegram_id == telegram_id) else None
    if target is None:
        target = (
            Customer.objects.filter(telegram_id=telegram_id, is_bot_admin=True)
            .exclude(active_banned_customers_q())
            .only("id", "telegram_id", "is_bot_admin", "bot_admin_role", "is_banned", "banned_until")
            .first()
        )
    if target is None or not target.is_bot_admin or target.is_currently_banned():
        return None
    role = target.bot_admin_role or ROLE_FULL_ADMIN
    return role if role in Customer.BotAdminRole.values else ROLE_FULL_ADMIN


def has_bot_permission(
    telegram_id: int | None,
    scope: str = SCOPE_ANY_STAFF,
    *,
    customer: Customer | None = None,
) -> bool:
    role = resolve_bot_staff_role(telegram_id, customer=customer)
    if role is None:
        return False
    allowed = _SCOPE_ALLOWED_ROLES.get(scope, _SCOPE_ALLOWED_ROLES[SCOPE_SUPER])
    return role in allowed


def bot_role_display_label(role: str | None, *, short: bool = False) -> str:
    if not role:
        return "⚪ کاربر عادی (بدون دسترسی مدیریت)"
    table = ROLE_SHORT_LABELS if short else ROLE_LABELS
    return table.get(role, role)


def authorized_chat_ids_for_scope(scope: str = SCOPE_ANY_STAFF) -> list[int]:
    """Return sorted non-banned Telegram chat IDs authorized for a given operational scope."""
    allowed_roles = _SCOPE_ALLOWED_ROLES.get(scope, _SCOPE_ALLOWED_ROLES[SCOPE_SUPER])
    chat_ids: set[int] = set()
    if ROLE_OWNER in allowed_roles:
        chat_ids.update(int(uid) for uid in settings.BOT_ADMIN_IDS if isinstance(uid, int) and uid > 0)

    db_roles = [r for r in allowed_roles if r != ROLE_OWNER]
    if db_roles:
        db_ids = (
            Customer.objects.filter(
                is_bot_admin=True,
                bot_admin_role__in=db_roles,
                telegram_id__gt=0,
            )
            .exclude(active_banned_customers_q())
            .values_list("telegram_id", flat=True)
        )
        chat_ids.update(int(uid) for uid in db_ids if uid and uid > 0)
    return sorted(chat_ids)


@transaction.atomic
def set_customer_bot_admin_role(
    *,
    customer_id: int,
    is_admin: bool,
    role: str = ROLE_FULL_ADMIN,
    actor_telegram_id: int | None = None,
    actor_is_web_superuser: bool = False,
) -> Customer:
    """Assign, change, or revoke a customer's in-bot operator/admin role with privilege-escalation guards."""
    if not actor_is_web_superuser:
        if not has_bot_permission(actor_telegram_id, SCOPE_SUPER):
            raise ValidationError("شما مجوز تغییر نقش اپراتورهای ربات را ندارید.")

    target = Customer.objects.select_for_update().filter(pk=customer_id).first()
    if target is None:
        raise ValidationError("کاربر مورد نظر یافت نشد.")

    if target.telegram_id in settings.BOT_ADMIN_IDS and not is_admin:
        raise ValidationError(
            "این شناسه در متغیر محیطی BOT_ADMIN_IDS به‌عنوان مالک اصلی ثبت شده است و قابل لغو از پنل نیست."
        )

    # Non-owner full_admins cannot grant/revoke full_admin on others (only owners or web superusers can).
    if not actor_is_web_superuser and actor_telegram_id not in settings.BOT_ADMIN_IDS:
        if role == ROLE_FULL_ADMIN or (target.is_bot_admin and target.bot_admin_role == ROLE_FULL_ADMIN):
            raise ValidationError("اعطا یا تغییر نقش «مدیر کامل» فقط توسط مالک اصلی ربات (BOT_ADMIN_IDS) مجاز است.")

    if not is_admin:
        target.is_bot_admin = False
        target.bot_admin_role = ROLE_FULL_ADMIN
        target.save(update_fields=["is_bot_admin", "bot_admin_role"])
        return target

    if target.is_currently_banned():
        raise ValidationError("ابتدا مسدودیت (Ban) کاربر را برطرف کنید، سپس نقش اپراتوری بدهید.")
    if role not in Customer.BotAdminRole.values:
        raise ValidationError("نقش انتخاب‌شده معتبر نیست.")

    target.is_bot_admin = True
    target.bot_admin_role = role
    target.save(update_fields=["is_bot_admin", "bot_admin_role"])
    return target
