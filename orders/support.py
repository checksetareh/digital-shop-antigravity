"""Shared two-way support ticket business logic and lease-fenced Telegram notification outbox."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from secrets import randbelow, token_hex
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.utils import timezone

from catalog.models import StorefrontSettings
from catalog.selectors import get_storefront_config
from config.operations import observe
from .bot_permissions import SCOPE_TICKETS, authorized_chat_ids_for_scope
from .models import Customer, Order, SupportMessage, SupportNotification, SupportTicket
from .vip import assert_customer_not_banned


MAX_OPEN_TICKETS_PER_CUSTOMER = 5
MIN_TICKET_MESSAGE_LENGTH = 4
MAX_TICKET_MESSAGE_LENGTH = 2000
MAX_TICKET_ATTACHMENT_BYTES = 8 * 1024 * 1024
PHOTO_ONLY_PLACEHOLDER_BODY = "📎 [تصویر پیوست]"
NOTIFICATION_LEASE_SECONDS = 120


@dataclass(frozen=True, slots=True)
class SupportNotificationLease:
    notification_id: int
    token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class SupportNotificationPayload:
    notification_id: int
    chat_id: int
    recipient_kind: str
    ticket_id: int
    ticket_number: str
    ticket_subject: str
    ticket_status: str
    customer_name: str
    order_number: str
    message_body: str
    message_id: int = 0
    attachment_telegram_file_id: str = ""
    attachment_image_path: str = ""


@transaction.atomic
def toggle_support_tickets_flag() -> StorefrontSettings:
    existing = StorefrontSettings.objects.select_for_update().filter(pk=1).first()
    if existing is None:
        return StorefrontSettings.objects.create(
            pk=1,
            store_name=settings.BOT_STORE_NAME,
            website_url=settings.BOT_WEBSITE_URL,
            support_url=settings.BOT_SUPPORT_URL,
            store_credit_enabled=settings.STORE_CREDIT_ENABLED,
            support_tickets_enabled=not settings.SUPPORT_TICKETS_ENABLED,
        )
    existing.support_tickets_enabled = not existing.support_tickets_enabled
    existing.save(update_fields=["support_tickets_enabled", "updated_at"])
    return existing


def _detect_safe_image_extension(header: bytes) -> str | None:
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def validate_ticket_uploaded_image(uploaded_file: UploadedFile | None) -> UploadedFile | None:
    if uploaded_file is None:
        return None
    size = int(getattr(uploaded_file, "size", 0) or 0)
    if size <= 0:
        raise ValidationError("فایل تصویر پیوست خالی است.")
    if size > MAX_TICKET_ATTACHMENT_BYTES:
        raise ValidationError("حجم تصویر پیوست نباید بیشتر از ۸ مگابایت باشد.")
    pos = uploaded_file.tell() if hasattr(uploaded_file, "tell") else 0
    header = uploaded_file.read(16)
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(pos)
    ext = _detect_safe_image_extension(header)
    if ext is None:
        raise ValidationError("فرمت فایل پیوست معتبر نیست. فقط تصاویر JPG، PNG، WebP یا GIF مجازند.")
    uploaded_file.name = f"ticket_{token_hex(8)}{ext}"
    return uploaded_file


def clean_telegram_photo_file_id(raw_file_id: str | None) -> str:
    cleaned = (raw_file_id or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 255 or any(ch.isspace() for ch in cleaned):
        raise ValidationError("شناسهٔ تصویر تلگرام معتبر نیست.")
    return cleaned


def clean_ticket_body(raw_body: str | None, *, has_attachment: bool = False) -> str:
    if raw_body is None and has_attachment:
        raw_body = ""
    if not isinstance(raw_body, str):
        raise ValidationError("متن پیام تیکت معتبر نیست.")
    normalized = "\n".join(line.rstrip() for line in raw_body.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    if has_attachment and not normalized:
        return PHOTO_ONLY_PLACEHOLDER_BODY
    if not has_attachment and len(normalized) < MIN_TICKET_MESSAGE_LENGTH:
        raise ValidationError(f"متن پیام باید حداقل {MIN_TICKET_MESSAGE_LENGTH} نویسه باشد.")
    if len(normalized) > MAX_TICKET_MESSAGE_LENGTH:
        raise ValidationError(f"متن پیام نباید بیش از {MAX_TICKET_MESSAGE_LENGTH} نویسه باشد.")
    return normalized


def derive_ticket_subject(
    *,
    category: str,
    body: str,
    order: Order | None = None,
    explicit_subject: str = "",
) -> str:
    cleaned_explicit = " ".join((explicit_subject or "").split())
    if cleaned_explicit:
        return cleaned_explicit[:150]
    if order is not None:
        prod = " ".join(order.product_name.split())[:55]
        return f"پیگیری سفارش {order.number[:12]} · {prod}"[:150]
    first_line = next((" ".join(line.split()) for line in body.splitlines() if line.strip()), "")
    if len(first_line) >= 6:
        return first_line[:90]
    return dict(SupportTicket.Category.choices).get(category, "درخواست پشتیبانی")


def authorized_admin_chat_ids() -> list[int]:
    return authorized_chat_ids_for_scope(SCOPE_TICKETS)


def _allocate_ticket_number() -> str:
    for _ in range(8):
        candidate = f"T-{100000 + randbelow(900000)}"
        if not SupportTicket.objects.filter(number=candidate).exists():
            return candidate
    return f"T-{token_hex(4).upper()}"


def _enqueue_admin_notifications(message: SupportMessage) -> None:
    admin_ids = authorized_admin_chat_ids()
    if not admin_ids:
        return
    SupportNotification.objects.bulk_create(
        [
            SupportNotification(
                message=message,
                recipient_kind=SupportNotification.Recipient.ADMIN,
                chat_id=chat_id,
            )
            for chat_id in admin_ids
        ],
        ignore_conflicts=True,
    )


@observe("support.ticket.create", expected=(ValidationError,))
@transaction.atomic
def create_support_ticket(
    *,
    customer: Customer,
    body: str,
    category: str = SupportTicket.Category.OTHER,
    order: Order | None = None,
    subject: str = "",
    attachment_telegram_file_id: str = "",
    attachment_image=None,
    require_enabled: bool = True,
) -> tuple[SupportTicket, SupportMessage]:
    if require_enabled and not get_storefront_config().support_tickets_enabled:
        raise ValidationError("سیستم تیکت پشتیبانی در حال حاضر غیرفعال است.")
    if category not in SupportTicket.Category.values:
        category = SupportTicket.Category.OTHER
    tg_fid = clean_telegram_photo_file_id(attachment_telegram_file_id)
    safe_img = validate_ticket_uploaded_image(attachment_image)
    has_att = bool(tg_fid or safe_img is not None)
    cleaned_body = clean_ticket_body(body, has_attachment=has_att)

    locked_customer = Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    assert_customer_not_banned(locked_customer)
    if order is not None:
        if order.customer_id != locked_customer.pk:
            raise ValidationError("این سفارش متعلق به حساب شما نیست.")
        category = SupportTicket.Category.ORDER

    open_count = SupportTicket.objects.filter(customer=customer, status=SupportTicket.Status.OPEN).count()
    if open_count >= MAX_OPEN_TICKETS_PER_CUSTOMER:
        raise ValidationError(
            "شما هم‌اکنون ۵ تیکت باز در انتظار پاسخ دارید. لطفاً تا پاسخ پشتیبانی صبر کنید یا در همان تیکت‌ها پیام بفرستید."
        )

    now = timezone.now()
    subject_source_body = "" if cleaned_body == PHOTO_ONLY_PLACEHOLDER_BODY else cleaned_body
    final_subject = derive_ticket_subject(
        category=category, body=subject_source_body, order=order, explicit_subject=subject,
    )
    ticket = None
    for _ in range(4):
        try:
            with transaction.atomic():
                ticket = SupportTicket.objects.create(
                    number=_allocate_ticket_number(),
                    customer=customer,
                    order=order,
                    category=category,
                    subject=final_subject,
                    status=SupportTicket.Status.OPEN,
                    last_message_at=now,
                )
            break
        except IntegrityError:
            continue
    if ticket is None:
        raise ValidationError("ثبت تیکت موقتاً انجام نشد. دوباره تلاش کنید.")

    msg = SupportMessage.objects.create(
        ticket=ticket,
        sender=SupportMessage.Sender.CUSTOMER,
        body=cleaned_body,
        attachment_telegram_file_id=tg_fid,
        attachment_image=safe_img,
    )
    _enqueue_admin_notifications(msg)
    return ticket, msg


@observe("support.ticket.customer_reply", expected=(ValidationError,))
@transaction.atomic
def add_customer_ticket_reply(
    *,
    customer: Customer,
    ticket_id: int,
    body: str,
    attachment_telegram_file_id: str = "",
    attachment_image=None,
    require_enabled: bool = True,
) -> tuple[SupportTicket, SupportMessage]:
    assert_customer_not_banned(Customer.objects.get(pk=customer.pk))
    if require_enabled and not get_storefront_config().support_tickets_enabled:
        raise ValidationError("سیستم تیکت پشتیبانی در حال حاضر غیرفعال است.")
    tg_fid = clean_telegram_photo_file_id(attachment_telegram_file_id)
    safe_img = validate_ticket_uploaded_image(attachment_image)
    has_att = bool(tg_fid or safe_img is not None)
    cleaned_body = clean_ticket_body(body, has_attachment=has_att)
    ticket = SupportTicket.objects.select_for_update().filter(pk=ticket_id, customer=customer).first()
    if ticket is None:
        raise ValidationError("تیکت مورد نظر یافت نشد.")
    if ticket.status == SupportTicket.Status.CLOSED:
        raise ValidationError("این تیکت بسته شده است. در صورت نیاز تیکت جدیدی ثبت کنید.")

    now = timezone.now()
    msg = SupportMessage.objects.create(
        ticket=ticket,
        sender=SupportMessage.Sender.CUSTOMER,
        body=cleaned_body,
        attachment_telegram_file_id=tg_fid,
        attachment_image=safe_img,
    )
    ticket.status = SupportTicket.Status.OPEN
    ticket.last_message_at = now
    ticket.save(update_fields=["status", "last_message_at", "updated_at"])
    _enqueue_admin_notifications(msg)
    return ticket, msg


@observe("support.ticket.staff_reply", expected=(ValidationError,))
@transaction.atomic
def reply_to_support_ticket(
    *,
    ticket_id: int,
    body: str,
    author_staff=None,
    author_telegram_id: int | None = None,
    attachment_telegram_file_id: str = "",
    attachment_image=None,
    close_ticket: bool = False,
) -> tuple[SupportTicket, SupportMessage]:
    tg_fid = clean_telegram_photo_file_id(attachment_telegram_file_id)
    safe_img = validate_ticket_uploaded_image(attachment_image)
    has_att = bool(tg_fid or safe_img is not None)
    cleaned_body = clean_ticket_body(body, has_attachment=has_att)
    ticket = (
        SupportTicket.objects.select_for_update()
        .select_related("customer")
        .filter(pk=ticket_id)
        .first()
    )
    if ticket is None:
        raise ValidationError("تیکت مورد نظر یافت نشد.")

    now = timezone.now()
    msg = SupportMessage.objects.create(
        ticket=ticket,
        sender=SupportMessage.Sender.STAFF,
        author_staff=author_staff,
        author_telegram_id=author_telegram_id,
        body=cleaned_body,
        attachment_telegram_file_id=tg_fid,
        attachment_image=safe_img,
    )
    if close_ticket:
        ticket.status = SupportTicket.Status.CLOSED
        ticket.closed_at = now
    else:
        ticket.status = SupportTicket.Status.ANSWERED
        ticket.closed_at = None
    ticket.last_message_at = now
    ticket.save(update_fields=["status", "closed_at", "last_message_at", "updated_at"])

    if ticket.customer.telegram_id > 0:
        SupportNotification.objects.get_or_create(
            message=msg,
            chat_id=ticket.customer.telegram_id,
            defaults={"recipient_kind": SupportNotification.Recipient.CUSTOMER},
        )
    return ticket, msg


@transaction.atomic
def close_support_ticket(*, ticket_id: int, customer: Customer | None = None) -> SupportTicket:
    qs = SupportTicket.objects.select_for_update().filter(pk=ticket_id)
    if customer is not None:
        qs = qs.filter(customer=customer)
    ticket = qs.first()
    if ticket is None:
        raise ValidationError("تیکت مورد نظر یافت نشد.")
    if ticket.status != SupportTicket.Status.CLOSED:
        ticket.status = SupportTicket.Status.CLOSED
        ticket.closed_at = timezone.now()
        ticket.save(update_fields=["status", "closed_at", "updated_at"])
    return ticket


@transaction.atomic
def reopen_support_ticket(*, ticket_id: int) -> SupportTicket:
    ticket = SupportTicket.objects.select_for_update().filter(pk=ticket_id).first()
    if ticket is None:
        raise ValidationError("تیکت مورد نظر یافت نشد.")
    if ticket.status == SupportTicket.Status.CLOSED:
        ticket.status = SupportTicket.Status.OPEN
        ticket.closed_at = None
        ticket.save(update_fields=["status", "closed_at", "updated_at"])
    return ticket


# ---------------------------------------------------------------------------
# Lease-Fenced Outbox Claim / Load / Finish / Fail
# ---------------------------------------------------------------------------


@transaction.atomic
def claim_support_notification() -> SupportNotificationLease | None:
    ready = Q(status=SupportNotification.Status.PENDING, available_at__lte=Now())
    expired = Q(status=SupportNotification.Status.PROCESSING, lease_until__lte=Now())
    notif = (
        SupportNotification.objects.select_for_update(skip_locked=True)
        .filter(ready | expired)
        .order_by("available_at", "id")
        .first()
    )
    if notif is None:
        return None
    if notif.status == SupportNotification.Status.PROCESSING:
        notif.automatic_retries += 1
    notif.status = SupportNotification.Status.PROCESSING
    notif.attempts += 1
    notif.lease_token = uuid4()
    notif.lease_until = Now() + timedelta(seconds=NOTIFICATION_LEASE_SECONDS)
    notif.save(update_fields=["status", "attempts", "lease_token", "lease_until", "automatic_retries"])
    return SupportNotificationLease(notif.pk, notif.lease_token, notif.attempts)


def _current_notif_lease(lease: SupportNotificationLease):
    return SupportNotification.objects.filter(
        pk=lease.notification_id,
        status=SupportNotification.Status.PROCESSING,
        lease_token=lease.token,
        lease_until__gt=Now(),
    )


def load_support_notification(lease: SupportNotificationLease) -> SupportNotificationPayload | None:
    notif = (
        _current_notif_lease(lease)
        .select_related("message__ticket__customer", "message__ticket__order")
        .first()
    )
    if notif is None:
        return None
    msg = notif.message
    ticket = msg.ticket
    local_img_path = ""
    if msg.attachment_image:
        try:
            candidate_path = msg.attachment_image.path
            if Path(candidate_path).is_file():
                local_img_path = candidate_path
        except (ValueError, NotImplementedError, OSError):
            local_img_path = ""
    return SupportNotificationPayload(
        notification_id=notif.pk,
        chat_id=notif.chat_id,
        recipient_kind=notif.recipient_kind,
        ticket_id=ticket.pk,
        ticket_number=ticket.number,
        ticket_subject=ticket.subject,
        ticket_status=ticket.status,
        customer_name=ticket.customer.display_name,
        order_number=ticket.order.number if ticket.order_id else "",
        message_body=msg.body,
        message_id=msg.pk,
        attachment_telegram_file_id=(msg.attachment_telegram_file_id or "").strip(),
        attachment_image_path=local_img_path,
    )


def finish_support_notification(lease: SupportNotificationLease, telegram_message_id: int) -> bool:
    if not isinstance(telegram_message_id, int) or isinstance(telegram_message_id, bool) or telegram_message_id <= 0:
        raise ValueError("Invalid Telegram message ID.")
    return bool(
        _current_notif_lease(lease).update(
            status=SupportNotification.Status.DELIVERED,
            delivered_at=Now(),
            telegram_message_id=telegram_message_id,
            lease_token=None,
            lease_until=None,
            last_error="",
            last_error_at=None,
        )
    )


def fail_support_notification(
    lease: SupportNotificationLease,
    reason: str,
    *,
    retry_after: int | None = None,
) -> bool:
    error = reason if reason in SupportNotification.Error.values else SupportNotification.Error.INVALID_RESPONSE
    changes = {
        "last_error": error,
        "last_error_at": Now(),
        "lease_token": None,
        "lease_until": None,
    }
    if retry_after is None:
        changes["status"] = SupportNotification.Status.FAILED
    else:
        changes["status"] = SupportNotification.Status.PENDING
        changes["available_at"] = Now() + timedelta(seconds=max(1, retry_after))
        changes["automatic_retries"] = F("automatic_retries") + 1
    return bool(_current_notif_lease(lease).update(**changes))
