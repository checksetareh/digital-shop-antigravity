"""Shared targeted Telegram broadcast campaign engine with rate-limit-safe lease-fenced queue."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, Exists, F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, Now
from django.utils import timezone

from catalog.models import Product, TOMAN_UNIT
from .models import BroadcastCampaign, BroadcastRecipient, CreditEntry, Customer, Order
from .vip import active_banned_customers_q


BROADCAST_LEASE_SECONDS = 120
_ZERO = Decimal(0)
_DEC_FIELD = DecimalField(max_digits=24, decimal_places=0)


@dataclass(frozen=True, slots=True)
class BroadcastRecipientLease:
    recipient_id: int
    campaign_id: int
    token: UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class BroadcastRecipientPayload:
    recipient_id: int
    campaign_id: int
    chat_id: int
    body: str
    button_kind: str
    button_label: str
    button_url: str


def resolve_broadcast_audience_queryset(*, audience: str, target_product_id: int | None = None):
    base = Customer.objects.filter(telegram_id__gt=0).exclude(active_banned_customers_q())
    confirmed_for_customer = Order.objects.filter(
        customer_id=OuterRef("pk"),
        status=Order.Status.CONFIRMED,
    )

    if audience == BroadcastCampaign.Audience.ALL:
        return base.order_by("pk")

    if audience == BroadcastCampaign.Audience.BUYERS:
        return base.filter(Exists(confirmed_for_customer)).order_by("pk")

    if audience == BroadcastCampaign.Audience.NON_BUYERS:
        return base.exclude(Exists(confirmed_for_customer)).order_by("pk")

    if audience == BroadcastCampaign.Audience.PRODUCT_BUYERS:
        if not target_product_id:
            return base.none()
        prod_name = Product.objects.filter(pk=target_product_id).values_list("name", flat=True).first()
        prod_order_q = Q(plan__product_id=target_product_id)
        if prod_name:
            prod_order_q |= Q(plan__isnull=True, product_name=prod_name)
        product_orders = Order.objects.filter(
            prod_order_q,
            customer_id=OuterRef("pk"),
            status=Order.Status.CONFIRMED,
        )
        return base.filter(Exists(product_orders)).order_by("pk")

    if audience == BroadcastCampaign.Audience.POSITIVE_WALLET:
        bal_sq = (
            CreditEntry.objects.filter(customer_id=OuterRef("pk"), confirmed=True, unit=TOMAN_UNIT)
            .order_by()
            .values("customer_id")
            .annotate(b=Sum("amount"))
            .values("b")
        )
        return (
            base.annotate(wallet_bal=Coalesce(Subquery(bal_sq), _ZERO, output_field=_DEC_FIELD))
            .filter(wallet_bal__gt=0)
            .order_by("pk")
        )

    return base.none()


def count_broadcast_audience(*, audience: str, target_product_id: int | None = None) -> int:
    return resolve_broadcast_audience_queryset(audience=audience, target_product_id=target_product_id).count()


def get_audience_counts_overview() -> dict[str, int]:
    return {
        BroadcastCampaign.Audience.ALL: count_broadcast_audience(audience=BroadcastCampaign.Audience.ALL),
        BroadcastCampaign.Audience.BUYERS: count_broadcast_audience(audience=BroadcastCampaign.Audience.BUYERS),
        BroadcastCampaign.Audience.NON_BUYERS: count_broadcast_audience(audience=BroadcastCampaign.Audience.NON_BUYERS),
        BroadcastCampaign.Audience.POSITIVE_WALLET: count_broadcast_audience(
            audience=BroadcastCampaign.Audience.POSITIVE_WALLET
        ),
    }


@transaction.atomic
def create_and_optionally_start_campaign(
    *,
    title: str,
    audience: str,
    body: str,
    target_product: Product | None = None,
    button_kind: str = BroadcastCampaign.ButtonKind.NONE,
    button_label: str = "",
    button_url: str = "",
    created_by=None,
    created_by_telegram_id: int | None = None,
    start_immediately: bool = False,
) -> BroadcastCampaign:
    campaign = BroadcastCampaign(
        title=title,
        audience=audience,
        target_product=target_product,
        body=body,
        button_kind=button_kind,
        button_label=button_label,
        button_url=button_url,
        created_by=created_by,
        created_by_telegram_id=created_by_telegram_id,
    )
    campaign.full_clean()
    campaign.save()
    if start_immediately:
        return start_or_resume_broadcast_campaign(campaign.pk)
    return campaign


@transaction.atomic
def start_or_resume_broadcast_campaign(campaign_id: int) -> BroadcastCampaign:
    campaign = BroadcastCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.status == BroadcastCampaign.Status.RUNNING:
        return campaign
    if campaign.status in (BroadcastCampaign.Status.COMPLETED, BroadcastCampaign.Status.CANCELLED):
        raise ValidationError("این کمپین قبلاً پایان یافته یا لغو شده است.")

    if campaign.status == BroadcastCampaign.Status.DRAFT:
        audience_qs = resolve_broadcast_audience_queryset(
            audience=campaign.audience,
            target_product_id=campaign.target_product_id,
        )
        pairs = list(audience_qs.values_list("id", "telegram_id"))
        if not pairs:
            raise ValidationError("در حال حاضر هیچ کاربری در جامعهٔ هدف انتخاب‌شده وجود ندارد.")

        now = timezone.now()
        batch: list[BroadcastRecipient] = []
        for cust_id, tg_id in pairs:
            batch.append(
                BroadcastRecipient(
                    campaign_id=campaign.pk,
                    customer_id=cust_id,
                    chat_id=tg_id,
                    available_at=now,
                )
            )
            if len(batch) >= 1000:
                BroadcastRecipient.objects.bulk_create(batch, ignore_conflicts=True)
                batch.clear()
        if batch:
            BroadcastRecipient.objects.bulk_create(batch, ignore_conflicts=True)

        total = campaign.recipients.count()
        campaign.total_recipients = total
        campaign.started_at = now
        campaign.status = BroadcastCampaign.Status.RUNNING
        campaign.save(update_fields=["total_recipients", "started_at", "status", "updated_at"])
        return campaign

    # PAUSED -> RUNNING
    if not campaign.recipients.filter(
        status__in=(BroadcastRecipient.Status.PENDING, BroadcastRecipient.Status.PROCESSING)
    ).exists():
        campaign.status = BroadcastCampaign.Status.COMPLETED
        campaign.completed_at = timezone.now()
        campaign.save(update_fields=["status", "completed_at", "updated_at"])
        return campaign

    campaign.status = BroadcastCampaign.Status.RUNNING
    campaign.save(update_fields=["status", "updated_at"])
    return campaign


@transaction.atomic
def pause_broadcast_campaign(campaign_id: int) -> BroadcastCampaign:
    campaign = BroadcastCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.status != BroadcastCampaign.Status.RUNNING:
        raise ValidationError("فقط کمپین در حال ارسال قابل توقف موقت است.")
    campaign.status = BroadcastCampaign.Status.PAUSED
    campaign.save(update_fields=["status", "updated_at"])
    return campaign


@transaction.atomic
def cancel_broadcast_campaign(campaign_id: int) -> BroadcastCampaign:
    campaign = BroadcastCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.status in (BroadcastCampaign.Status.COMPLETED, BroadcastCampaign.Status.CANCELLED):
        raise ValidationError("این کمپین قبلاً پایان یافته یا لغو شده است.")
    campaign.status = BroadcastCampaign.Status.CANCELLED
    campaign.completed_at = timezone.now()
    campaign.save(update_fields=["status", "completed_at", "updated_at"])
    return campaign


def _maybe_mark_campaign_completed(campaign_id: int) -> None:
    has_unfinished = BroadcastRecipient.objects.filter(
        campaign_id=campaign_id,
        status__in=(BroadcastRecipient.Status.PENDING, BroadcastRecipient.Status.PROCESSING),
    ).exists()
    if not has_unfinished:
        BroadcastCampaign.objects.filter(
            pk=campaign_id,
            status=BroadcastCampaign.Status.RUNNING,
        ).update(
            status=BroadcastCampaign.Status.COMPLETED,
            completed_at=Now(),
            updated_at=Now(),
        )


# ---------------------------------------------------------------------------
# Lease-Fenced Outbox for Broadcast Recipients
# ---------------------------------------------------------------------------


@transaction.atomic
def claim_broadcast_recipient() -> BroadcastRecipientLease | None:
    ready = Q(status=BroadcastRecipient.Status.PENDING, available_at__lte=Now())
    expired = Q(status=BroadcastRecipient.Status.PROCESSING, lease_until__lte=Now())
    rcpt = (
        BroadcastRecipient.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(ready | expired, campaign__status=BroadcastCampaign.Status.RUNNING)
        .order_by("available_at", "id")
        .first()
    )
    if rcpt is None:
        return None
    if rcpt.status == BroadcastRecipient.Status.PROCESSING:
        rcpt.automatic_retries += 1
    rcpt.status = BroadcastRecipient.Status.PROCESSING
    rcpt.attempts += 1
    rcpt.lease_token = uuid4()
    rcpt.lease_until = Now() + timedelta(seconds=BROADCAST_LEASE_SECONDS)
    rcpt.save(update_fields=["status", "attempts", "lease_token", "lease_until", "automatic_retries"])
    return BroadcastRecipientLease(
        recipient_id=rcpt.pk,
        campaign_id=rcpt.campaign_id,
        token=rcpt.lease_token,
        attempts=rcpt.attempts,
    )


def _current_recipient_lease(lease: BroadcastRecipientLease):
    return BroadcastRecipient.objects.filter(
        pk=lease.recipient_id,
        status=BroadcastRecipient.Status.PROCESSING,
        lease_token=lease.token,
        lease_until__gt=Now(),
    )


def load_broadcast_recipient(lease: BroadcastRecipientLease) -> BroadcastRecipientPayload | None:
    rcpt = (
        _current_recipient_lease(lease)
        .select_related("campaign")
        .filter(campaign__status=BroadcastCampaign.Status.RUNNING)
        .first()
    )
    if rcpt is None:
        return None
    camp = rcpt.campaign
    return BroadcastRecipientPayload(
        recipient_id=rcpt.pk,
        campaign_id=camp.pk,
        chat_id=rcpt.chat_id,
        body=camp.body,
        button_kind=camp.button_kind,
        button_label=camp.button_label,
        button_url=camp.button_url,
    )


@transaction.atomic
def release_broadcast_recipient_lease(lease: BroadcastRecipientLease) -> bool:
    return bool(
        _current_recipient_lease(lease).update(
            status=BroadcastRecipient.Status.PENDING,
            lease_token=None,
            lease_until=None,
        )
    )


@transaction.atomic
def finish_broadcast_recipient(lease: BroadcastRecipientLease, telegram_message_id: int) -> bool:
    if not isinstance(telegram_message_id, int) or isinstance(telegram_message_id, bool) or telegram_message_id <= 0:
        raise ValueError("Invalid Telegram message ID.")
    updated = _current_recipient_lease(lease).update(
        status=BroadcastRecipient.Status.DELIVERED,
        delivered_at=Now(),
        telegram_message_id=telegram_message_id,
        lease_token=None,
        lease_until=None,
        last_error="",
        last_error_at=None,
    )
    if updated:
        BroadcastCampaign.objects.filter(pk=lease.campaign_id).update(
            sent_count=F("sent_count") + 1,
            updated_at=Now(),
        )
        _maybe_mark_campaign_completed(lease.campaign_id)
        return True
    return False


@transaction.atomic
def fail_broadcast_recipient(
    lease: BroadcastRecipientLease,
    reason: str,
    *,
    retry_after: int | None = None,
) -> bool:
    error = reason if reason in BroadcastRecipient.Error.values else BroadcastRecipient.Error.INVALID_RESPONSE
    changes = {
        "last_error": error,
        "last_error_at": Now(),
        "lease_token": None,
        "lease_until": None,
    }
    if retry_after is None:
        changes["status"] = BroadcastRecipient.Status.FAILED
    else:
        changes["status"] = BroadcastRecipient.Status.PENDING
        changes["available_at"] = Now() + timedelta(seconds=max(1, retry_after))
        changes["automatic_retries"] = F("automatic_retries") + 1
    updated = _current_recipient_lease(lease).update(**changes)
    if updated and retry_after is None:
        BroadcastCampaign.objects.filter(pk=lease.campaign_id).update(
            failed_count=F("failed_count") + 1,
            updated_at=Now(),
        )
        _maybe_mark_campaign_completed(lease.campaign_id)
    return bool(updated)
