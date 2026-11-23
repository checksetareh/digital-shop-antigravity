"""Database-backed storefront reads shared by every presentation layer."""

from django.db.models import Prefetch

from .models import Category, Product, ProductPlan


def get_sellable_categories():
    return Category.objects.sellable()


def get_sellable_products():
    return (
        Product.objects.sellable()
        .select_related("category")
        .prefetch_related(
            Prefetch(
                "plans",
                queryset=ProductPlan.objects.sellable(),
                to_attr="sellable_plans",
            )
        )
    )


def get_sellable_plans(product_id=None):
    plans = ProductPlan.objects.sellable().select_related("product__category")
    if product_id is not None:
        plans = plans.filter(product_id=product_id)
    return plans
