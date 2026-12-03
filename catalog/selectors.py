"""Database-backed storefront reads shared by every presentation layer."""

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import CharField, Count, FilteredRelation, Func, Max, Min, Prefetch, Q, Value

from .models import Category, Product, ProductPlan, StockUnit


def get_sellable_categories():
    return Category.objects.sellable()


LOW_STOCK_LIMIT = 2


def plans_with_stock_totals(plans):
    return plans.annotate(**{
        f"{status}_total": Count("stock_units", filter=Q(stock_units__status=status))
        for status in (StockUnit.Status.AVAILABLE, StockUnit.Status.RESERVED, StockUnit.Status.SOLD)
    })


def low_stock_plans():
    return plans_with_stock_totals(ProductPlan.objects.sellable()).filter(available_total__lte=LOW_STOCK_LIMIT)


def _plans_with_stock():
    return (
        ProductPlan.objects.sellable()
        .alias(free_units=FilteredRelation(
            "stock_units", condition=Q(stock_units__status=StockUnit.Status.AVAILABLE),
        ))
        .annotate(available_count=Count("free_units"))
        .order_by(*ProductPlan._meta.ordering)
    )


# PostgreSQL translate() drops characters with no corresponding destination.
_LETTERS_DIGITS = "يك٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹"
_CANONICAL = "یک01234567890123456789"
_SPACING = " \t\r\n\v\f\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000\u200c"
_NORMALIZE = str.maketrans(_LETTERS_DIGITS, _CANONICAL, _SPACING)


def normalize_product_search(term):
    return term.translate(_NORMALIZE)


def get_sellable_products(*, search=None):
    products = (
        Product.objects.sellable()
        .select_related("category")
        .prefetch_related(
            Prefetch(
                "plans",
                queryset=_plans_with_stock(),
                to_attr="sellable_plans",
            )
        )
    )
    return _filter_product_names(products, search)


def storefront_products(*, search=None):
    """One row per button; a single-plan button also carries its current price."""
    products = (
        Product.objects.sellable().only("name")
        .alias(free_units=FilteredRelation(
            "plans__stock_units", condition=Q(plans__stock_units__status=StockUnit.Status.AVAILABLE),
        ))
        .annotate(
            available_count=Count("free_units"), first_plan_id=Min("plans__pk"),
            last_plan_id=Max("plans__pk"), plan_price=Min("plans__price"),
        )
        .order_by(*Product._meta.ordering)
    )
    return _filter_product_names(products, search)


def _filter_product_names(products, search):
    if search is None:
        return products
    term = normalize_product_search(search)
    if not term:
        return products.none()
    return products.alias(search_name=Func(
        "name", Value(_LETTERS_DIGITS + _SPACING), Value(_CANONICAL),
        function="TRANSLATE", output_field=CharField(),
    )).filter(search_name__icontains=term)


def get_sellable_plans(product_id=None):
    plans = _plans_with_stock().select_related("product__category").annotate(
        delivery_kinds=ArrayAgg(
            "free_units__kind", distinct=True, filter=Q(free_units__kind__isnull=False), default=[],
        ),
    )
    if product_id is not None:
        plans = plans.filter(product_id=product_id)
    return plans
