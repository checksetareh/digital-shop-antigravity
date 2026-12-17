"""Shared catalog lifecycle rules."""

from .models import CatalogQuerySet, CategoryQuerySet, DiscountCodeQuerySet, ProductPlanQuerySet, ProductQuerySet


def deletion_block_reason(record):
    if record.is_active:
        return "این رکورد فعال است. برای حذف دائم، ابتدا آن را بایگانی کنید."
    # An archived child still depends on its parent. Check reverse references
    # using the unfiltered manager, including any future order references.
    for relation in record._meta.related_objects:
        children = relation.related_model._base_manager.filter(**{relation.field.name: record})
        if children.exists():
            return f"حذف ممکن نیست چون «{relation.related_model._meta.verbose_name}» به این رکورد وابسته است."
    return None


def archive_categories(categories: CategoryQuerySet) -> int:
    """Archive selected categories without changing their products or plans."""
    return categories.archive()


def restore_categories(categories: CategoryQuerySet) -> int:
    """Restore categories while preserving each child's independent state."""
    return categories.restore()


def archive_products(products: ProductQuerySet) -> int:
    """Archive only the selected products, preserving each plan's state."""
    return products.archive()


def restore_products(products: ProductQuerySet) -> int:
    return products.restore()


def archive_plans(plans: ProductPlanQuerySet) -> int:
    return plans.archive()


def restore_plans(plans: ProductPlanQuerySet) -> int:
    return plans.restore()


def archive_buttons(buttons: CatalogQuerySet) -> int:
    return buttons.archive()


def restore_buttons(buttons: CatalogQuerySet) -> int:
    return buttons.restore()


def archive_discount_codes(codes: DiscountCodeQuerySet) -> int:
    return codes.archive()


def restore_discount_codes(codes: DiscountCodeQuerySet) -> int:
    return codes.restore()
