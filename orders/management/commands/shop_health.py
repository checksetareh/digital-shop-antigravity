import json

from django.core.management.base import BaseCommand
from django.db.models import Count, F, Max, Q, Sum
from django.db.models.functions import Now

from orders.models import DeliveryJob
from orders.selectors import financial_review_order_ids


class Command(BaseCommand):
    help = "Print aggregate delivery and financial review metrics as a single JSON object."

    def handle(self, *args, **options):
        pending = Q(status=DeliveryJob.Status.PENDING)
        counts = {status: Count("pk", filter=Q(status=status)) for status in DeliveryJob.Status.values}
        metrics = DeliveryJob.objects.aggregate(
            **counts,
            pending_ready=Count("pk", filter=pending & Q(available_at__lte=Now())),
            pending_age_unknown=Count("pk", filter=pending & Q(queued_at__isnull=True)),
            max_known_age=Max(Now() - F("queued_at"), filter=pending),
            expired_leases=Count("pk", filter=Q(status=DeliveryJob.Status.PROCESSING, lease_until__lte=Now())),
            automatic_retries_scheduled_total=Sum("automatic_retries", default=0),
        )
        age = metrics.pop("max_known_age")
        known_age = max(0, int(age.total_seconds())) if age is not None else None
        metrics["oldest_known_pending_age_seconds"] = known_age
        metrics["oldest_pending_age_seconds"] = None if metrics["pending_age_unknown"] else known_age
        metrics["delivery_jobs"] = {status: metrics.pop(status) for status in DeliveryJob.Status.values}

        metrics["financial_review_orders"] = financial_review_order_ids().count()
        return json.dumps(metrics, sort_keys=True)
