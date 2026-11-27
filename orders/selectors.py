"""Read confirmed history for the authenticated customer."""

from .models import Customer, Order


def confirmed_purchases(customer: Customer):
    return (
        Order.objects.filter(customer=customer, status=Order.Status.CONFIRMED)
        .select_related("settlement")
        .order_by("-placed_at", "-pk")
    )
