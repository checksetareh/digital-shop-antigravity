"""Shared customer identity and credit accounting."""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Sum

from catalog.selectors import get_storefront_config
from .models import CreditEntry, Customer


def get_or_update_customer(*, telegram_id, display_name, username=None):
    username = username or ""
    customer, _ = Customer.objects.get_or_create(
        telegram_id=telegram_id,
        defaults={"display_name": display_name, "username": username},
    )
    if (customer.display_name, customer.username) != (display_name, username):
        customer.display_name = display_name
        customer.username = username
        customer.save(update_fields=["display_name", "username"])
    return customer


def record_credit(*, customer, amount, reference, unit, confirmed=True):
    """Replay the same event safely, including concurrent submissions."""
    amount = CreditEntry._meta.get_field("amount").clean(amount, None)
    reference = CreditEntry._meta.get_field("reference").clean(reference, None).strip()
    if not reference:
        raise ValidationError("مرجع رویداد اعتبار الزامی است.")
    unit = CreditEntry._meta.get_field("unit").clean((unit or "").strip(), None)
    confirmed = CreditEntry._meta.get_field("confirmed").clean(confirmed, None)
    entry, created = CreditEntry.objects.get_or_create(
        reference=reference,
        defaults={"customer": customer, "amount": amount, "unit": unit, "confirmed": confirmed},
    )
    if not created and (entry.customer_id, entry.amount, entry.unit, entry.confirmed) != (
        customer.pk, amount, unit, confirmed,
    ):
        raise ValidationError("مرجع این رویداد قبلاً با مشخصات دیگری ثبت شده است.")
    return entry


def get_credit_balance(customer):
    if not get_storefront_config().store_credit_enabled:
        return None
    confirmed = CreditEntry.objects.filter(customer=customer, confirmed=True, unit=CreditEntry.TOMAN)
    return confirmed.aggregate(balance=Sum("amount", default=Decimal(0)))["balance"]


def get_usd_credit_balance(customer) -> int | None:
    if not get_storefront_config().store_credit_enabled:
        return None
    confirmed = CreditEntry.objects.filter(customer=customer, confirmed=True, unit=CreditEntry.USD_CENTS)
    return int(confirmed.aggregate(balance=Sum("amount", default=Decimal(0)))["balance"])
