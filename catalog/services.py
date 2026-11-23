"""Shared catalog mutations; archived rows and plan values are retained."""

from .models import ProductPlanQuerySet, ProductQuerySet


def archive_products(products: ProductQuerySet) -> int:
    """Archive only the selected products, preserving each plan's state."""
    return products.archive()


def restore_products(products: ProductQuerySet) -> int:
    return products.restore()


def archive_plans(plans: ProductPlanQuerySet) -> int:
    return plans.archive()


def restore_plans(plans: ProductPlanQuerySet) -> int:
    return plans.restore()
