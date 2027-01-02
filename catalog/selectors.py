"""Database-backed storefront reads shared by every presentation layer."""

from dataclasses import dataclass
from decimal import Decimal
import json

from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg, BoolOr
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import (
    BooleanField,
    CharField,
    Count,
    Exists,
    FilteredRelation,
    Func,
    IntegerField,
    Max,
    Min,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce

from .models import (
    Category,
    DEFAULT_BOT_RATE_LIMIT_PER_WINDOW,
    DEFAULT_BULK_MAX_QUANTITY,
    DEFAULT_EMPTY_CATALOG_MESSAGE,
    DEFAULT_FORCED_JOIN_MESSAGE,
    DEFAULT_MAINTENANCE_MESSAGE,
    DEFAULT_MAX_ACTIVE_RESERVATIONS,
    DEFAULT_RENEWAL_DAYS_BEFORE,
    DEFAULT_SALES_PAUSE_MESSAGE,
    DEFAULT_STOREFRONT_TAGLINE,
    DEFAULT_STOREFRONT_WELCOME,
    DEFAULT_SUPPORT_FAQ_INTRO,
    DEFAULT_SUPPORT_FAQ_MAX_ITEMS,
    DiscountCode,
    MAX_ACTIVE_RESERVATIONS_LIMIT,
    MAX_RENEWAL_DAYS_BEFORE,
    MAX_SUPPORT_FAQ_ITEMS_LIMIT,
    Product,
    ProductPlan,
    RequiredJoinTarget,
    StockUnit,
    StorefrontButton,
    StorefrontSettings,
    SupportFaqItem,
    parse_bulk_preset_quantities,
)


DEFAULT_FEATURED_LIMIT = 3
_STOREFRONT_SETTINGS_FIELDS = (
    "store_name",
    "tagline",
    "welcome_note",
    "empty_catalog_message",
    "website_url",
    "support_url",
    "featured_products_limit",
    "store_credit_enabled",
    "support_tickets_enabled",
    "forced_join_enabled",
    "forced_join_message",
    "bulk_purchase_enabled",
    "bulk_preset_quantities",
    "bulk_custom_quantity_enabled",
    "bulk_max_quantity",
    "renewal_reminders_enabled",
    "renewal_days_before",
    "renewal_notify_on_expiry_day",
    "renewal_purchase_button_enabled",
    "renewal_discount_percent",
    "warranty_claims_enabled",
    "warranty_auto_replace_enabled",
    "persistent_menu_keyboard_enabled",
    "persistent_menu_show_purchases",
    "persistent_menu_show_admin_shortcut",
    "telegram_commands_menu_enabled",
    "web_csv_export_enabled",
    "max_active_reservations_enabled",
    "max_active_reservations_per_customer",
    "bot_rate_limit_enabled",
    "bot_rate_limit_per_window",
    "maintenance_mode_enabled",
    "maintenance_message",
    "sales_paused_enabled",
    "sales_pause_message",
    "deep_linking_enabled",
    "inline_mode_enabled",
    "support_faq_enabled",
    "support_faq_intro_text",
    "support_faq_max_items",
)


@dataclass(frozen=True, slots=True)
class StorefrontConfig:
    store_name: str
    tagline: str
    welcome_note: str
    empty_catalog_message: str
    website_url: str
    support_url: str
    featured_limit: int
    store_credit_enabled: bool
    support_tickets_enabled: bool = False
    forced_join_enabled: bool = True
    forced_join_message: str = DEFAULT_FORCED_JOIN_MESSAGE
    bulk_purchase_enabled: bool = True
    bulk_preset_quantities: tuple[int, ...] = (1, 3, 5, 10)
    bulk_custom_quantity_enabled: bool = True
    bulk_max_quantity: int = DEFAULT_BULK_MAX_QUANTITY
    renewal_reminders_enabled: bool = False
    renewal_days_before: int = DEFAULT_RENEWAL_DAYS_BEFORE
    renewal_notify_on_expiry_day: bool = True
    renewal_purchase_button_enabled: bool = False
    renewal_discount_percent: int = 0
    warranty_claims_enabled: bool = True
    warranty_auto_replace_enabled: bool = True
    persistent_menu_keyboard_enabled: bool = False
    persistent_menu_show_purchases: bool = True
    persistent_menu_show_admin_shortcut: bool = True
    telegram_commands_menu_enabled: bool = True
    web_csv_export_enabled: bool = True
    max_active_reservations_enabled: bool = True
    max_active_reservations_per_customer: int = DEFAULT_MAX_ACTIVE_RESERVATIONS
    bot_rate_limit_enabled: bool = False
    bot_rate_limit_per_window: int = DEFAULT_BOT_RATE_LIMIT_PER_WINDOW
    maintenance_mode_enabled: bool = False
    maintenance_message: str = DEFAULT_MAINTENANCE_MESSAGE
    sales_paused_enabled: bool = False
    sales_pause_message: str = DEFAULT_SALES_PAUSE_MESSAGE
    deep_linking_enabled: bool = True
    inline_mode_enabled: bool = True
    support_faq_enabled: bool = True
    support_faq_intro_text: str = DEFAULT_SUPPORT_FAQ_INTRO
    support_faq_max_items: int = DEFAULT_SUPPORT_FAQ_MAX_ITEMS
    from_database: bool = False


@dataclass(frozen=True, slots=True)
class StorefrontProductItem:
    pk: int
    name: str
    available_count: int
    first_plan_id: int
    last_plan_id: int
    plan_price: Decimal
    has_manual_plan: bool = False
    has_supplier_plan: bool = False
    plan_usd_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class StorefrontButtonItem:
    pk: int
    label: str
    kind: str
    row: int
    url: str
    category_id: int | None


@dataclass(frozen=True, slots=True)
class HomeSnapshot:
    config: StorefrontConfig
    products: list[StorefrontProductItem]
    buttons: list[StorefrontButtonItem]


def _build_storefront_config(data: dict | None) -> StorefrontConfig:
    if data is None:
        return StorefrontConfig(
            store_name=settings.BOT_STORE_NAME,
            tagline=DEFAULT_STOREFRONT_TAGLINE,
            welcome_note=DEFAULT_STOREFRONT_WELCOME,
            empty_catalog_message=DEFAULT_EMPTY_CATALOG_MESSAGE,
            website_url=settings.BOT_WEBSITE_URL,
            support_url=settings.BOT_SUPPORT_URL,
            featured_limit=DEFAULT_FEATURED_LIMIT,
            store_credit_enabled=settings.STORE_CREDIT_ENABLED,
            support_tickets_enabled=settings.SUPPORT_TICKETS_ENABLED,
            forced_join_enabled=settings.FORCED_JOIN_ENABLED,
            forced_join_message=DEFAULT_FORCED_JOIN_MESSAGE,
            bulk_purchase_enabled=True,
            bulk_preset_quantities=(1, 3, 5, 10),
            bulk_custom_quantity_enabled=True,
            bulk_max_quantity=DEFAULT_BULK_MAX_QUANTITY,
            from_database=False,
        )
    max_qty = int(data.get("bulk_max_quantity") or DEFAULT_BULK_MAX_QUANTITY)
    return StorefrontConfig(
        store_name=(data["store_name"] or "").strip() or settings.BOT_STORE_NAME,
        tagline=(data["tagline"] or "").strip() or DEFAULT_STOREFRONT_TAGLINE,
        welcome_note=(data["welcome_note"] or "").strip() or DEFAULT_STOREFRONT_WELCOME,
        empty_catalog_message=(data["empty_catalog_message"] or "").strip() or DEFAULT_EMPTY_CATALOG_MESSAGE,
        website_url=(data["website_url"] or "").strip(),
        support_url=(data["support_url"] or "").strip(),
        featured_limit=int(data["featured_products_limit"]),
        store_credit_enabled=bool(data["store_credit_enabled"]),
        support_tickets_enabled=bool(data.get("support_tickets_enabled", False)),
        forced_join_enabled=bool(data.get("forced_join_enabled", True)),
        forced_join_message=(data.get("forced_join_message") or "").strip() or DEFAULT_FORCED_JOIN_MESSAGE,
        bulk_purchase_enabled=bool(data.get("bulk_purchase_enabled", True)),
        bulk_preset_quantities=parse_bulk_preset_quantities(
            data.get("bulk_preset_quantities"),
            max_quantity=max_qty,
            strict=False,
        ),
        bulk_custom_quantity_enabled=bool(data.get("bulk_custom_quantity_enabled", True)),
        bulk_max_quantity=max_qty,
        renewal_reminders_enabled=bool(data.get("renewal_reminders_enabled", False)),
        renewal_days_before=max(1, min(int(data.get("renewal_days_before") or DEFAULT_RENEWAL_DAYS_BEFORE), MAX_RENEWAL_DAYS_BEFORE)),
        renewal_notify_on_expiry_day=bool(data.get("renewal_notify_on_expiry_day", True)),
        renewal_purchase_button_enabled=bool(data.get("renewal_purchase_button_enabled", False)),
        renewal_discount_percent=max(0, min(int(data.get("renewal_discount_percent") or 0), 100)),
        warranty_claims_enabled=bool(data.get("warranty_claims_enabled", True)),
        warranty_auto_replace_enabled=bool(data.get("warranty_auto_replace_enabled", True)),
        persistent_menu_keyboard_enabled=bool(data.get("persistent_menu_keyboard_enabled", False)),
        persistent_menu_show_purchases=bool(data.get("persistent_menu_show_purchases", True)),
        persistent_menu_show_admin_shortcut=bool(data.get("persistent_menu_show_admin_shortcut", True)),
        telegram_commands_menu_enabled=bool(data.get("telegram_commands_menu_enabled", True)),
        web_csv_export_enabled=bool(data.get("web_csv_export_enabled", True)),
        max_active_reservations_enabled=bool(data.get("max_active_reservations_enabled", True)),
        max_active_reservations_per_customer=max(
            1,
            min(
                int(data.get("max_active_reservations_per_customer") or DEFAULT_MAX_ACTIVE_RESERVATIONS),
                MAX_ACTIVE_RESERVATIONS_LIMIT,
            ),
        ),
        bot_rate_limit_enabled=bool(data.get("bot_rate_limit_enabled", False)),
        bot_rate_limit_per_window=max(
            5,
            min(int(data.get("bot_rate_limit_per_window") or DEFAULT_BOT_RATE_LIMIT_PER_WINDOW), 120),
        ),
        maintenance_mode_enabled=bool(data.get("maintenance_mode_enabled", False)),
        maintenance_message=(data.get("maintenance_message") or "").strip() or DEFAULT_MAINTENANCE_MESSAGE,
        sales_paused_enabled=bool(data.get("sales_paused_enabled", False)),
        sales_pause_message=(data.get("sales_pause_message") or "").strip() or DEFAULT_SALES_PAUSE_MESSAGE,
        deep_linking_enabled=bool(data.get("deep_linking_enabled", True)),
        inline_mode_enabled=bool(data.get("inline_mode_enabled", True)),
        support_faq_enabled=bool(data.get("support_faq_enabled", True)),
        support_faq_intro_text=(data.get("support_faq_intro_text") or "").strip() or DEFAULT_SUPPORT_FAQ_INTRO,
        support_faq_max_items=max(
            1,
            min(
                int(data.get("support_faq_max_items") or DEFAULT_SUPPORT_FAQ_MAX_ITEMS),
                MAX_SUPPORT_FAQ_ITEMS_LIMIT,
            ),
        ),
        from_database=True,
    )


_TOGGLEABLE_STOREFRONT_FLAGS = {
    "store_credit_enabled",
    "support_tickets_enabled",
    "forced_join_enabled",
    "bulk_purchase_enabled",
    "bulk_custom_quantity_enabled",
    "renewal_reminders_enabled",
    "renewal_notify_on_expiry_day",
    "renewal_purchase_button_enabled",
    "warranty_claims_enabled",
    "warranty_auto_replace_enabled",
    "persistent_menu_keyboard_enabled",
    "persistent_menu_show_purchases",
    "persistent_menu_show_admin_shortcut",
    "telegram_commands_menu_enabled",
    "web_csv_export_enabled",
    "max_active_reservations_enabled",
    "bot_rate_limit_enabled",
    "maintenance_mode_enabled",
    "sales_paused_enabled",
    "deep_linking_enabled",
    "inline_mode_enabled",
    "support_faq_enabled",
}


@transaction.atomic
def toggle_storefront_flag(flag_name: str) -> StorefrontSettings:
    if flag_name not in _TOGGLEABLE_STOREFRONT_FLAGS:
        raise ValidationError("گزینهٔ تنظیمات فروشگاه معتبر نیست.")
    obj, _ = StorefrontSettings.objects.select_for_update().get_or_create(pk=1)
    setattr(obj, flag_name, not getattr(obj, flag_name))
    obj.save(update_fields=[flag_name, "updated_at"])
    return obj


@transaction.atomic
def update_storefront_renewal_numbers(*, days_before: int | None = None, discount_percent: int | None = None) -> StorefrontSettings:
    obj, _ = StorefrontSettings.objects.select_for_update().get_or_create(pk=1)
    update_fields = ["updated_at"]
    if days_before is not None:
        if not 1 <= int(days_before) <= MAX_RENEWAL_DAYS_BEFORE:
            raise ValidationError(f"تعداد روز یادآوری پیش از انقضا باید بین ۱ تا {MAX_RENEWAL_DAYS_BEFORE} باشد.")
        obj.renewal_days_before = int(days_before)
        update_fields.append("renewal_days_before")
    if discount_percent is not None:
        if not 0 <= int(discount_percent) <= 100:
            raise ValidationError("درصد تخفیف تشویقی تمدید سریع باید بین ۰ تا ۱۰۰ باشد.")
        obj.renewal_discount_percent = int(discount_percent)
        update_fields.append("renewal_discount_percent")
    obj.save(update_fields=update_fields)
    return obj


@transaction.atomic
def update_storefront_security_settings(
    *,
    max_active_reservations: int | None = None,
    rate_limit_per_window: int | None = None,
    maintenance_message: str | None = None,
    sales_pause_message: str | None = None,
) -> StorefrontSettings:
    obj, _ = StorefrontSettings.objects.select_for_update().get_or_create(pk=1)
    update_fields = ["updated_at"]
    if max_active_reservations is not None:
        val = int(max_active_reservations)
        if not 1 <= val <= MAX_ACTIVE_RESERVATIONS_LIMIT:
            raise ValidationError(f"سقف رزرو باز هم‌زمان باید بین ۱ تا {MAX_ACTIVE_RESERVATIONS_LIMIT} سفارش باشد.")
        obj.max_active_reservations_per_customer = val
        update_fields.append("max_active_reservations_per_customer")
    if rate_limit_per_window is not None:
        val = int(rate_limit_per_window)
        if not 5 <= val <= 120:
            raise ValidationError("سقف درخواست ضداسپم در هر ۱۰ ثانیه باید بین ۵ تا ۱۲۰ باشد.")
        obj.bot_rate_limit_per_window = val
        update_fields.append("bot_rate_limit_per_window")
    if maintenance_message is not None:
        cleaned = (maintenance_message or "").strip()[:800]
        obj.maintenance_message = "" if cleaned in ("0", "-", "پیشفرض", "پیش‌فرض", "default") else cleaned
        update_fields.append("maintenance_message")
    if sales_pause_message is not None:
        cleaned = (sales_pause_message or "").strip()[:800]
        obj.sales_pause_message = "" if cleaned in ("0", "-", "پیشفرض", "پیش‌فرض", "default") else cleaned
        update_fields.append("sales_pause_message")
    obj.save(update_fields=update_fields)
    return obj


def get_storefront_config() -> StorefrontConfig:
    row = StorefrontSettings.objects.filter(pk=1).values(*_STOREFRONT_SETTINGS_FIELDS).first()
    return _build_storefront_config(row)


def get_active_storefront_buttons():
    sellable_categories = Category.objects.sellable().values("pk")
    return (
        StorefrontButton.objects.active()
        .filter(
            Q(kind__in=(StorefrontButton.Kind.PAGE, StorefrontButton.Kind.URL))
            | Q(kind=StorefrontButton.Kind.CATEGORY, category_id__in=sellable_categories)
        )
        .order_by(*StorefrontButton._meta.ordering)
    )


def get_active_storefront_page(button_id: int) -> StorefrontButton | None:
    return (
        StorefrontButton.objects.active()
        .filter(pk=button_id, kind=StorefrontButton.Kind.PAGE)
        .only("id", "label", "body")
        .first()
    )


def has_usable_discount_codes() -> bool:
    return DiscountCode.objects.usable_now().exists()


def get_active_support_faqs(
    *,
    for_warranty: bool = False,
    product_id: int | None = None,
    limit: int | None = None,
) -> list[SupportFaqItem]:
    """Return active pre-ticket FAQ items ordered by product match (if any), sort_order, and pk."""
    from django.db.models import Case, When

    allowed_scopes = (
        (SupportFaqItem.Scope.ALL, SupportFaqItem.Scope.WARRANTY)
        if for_warranty
        else (SupportFaqItem.Scope.ALL, SupportFaqItem.Scope.GENERAL)
    )
    qs = SupportFaqItem.objects.active().select_related("product").filter(scope__in=allowed_scopes)
    if product_id is not None:
        qs = qs.filter(Q(product__isnull=True) | Q(product_id=product_id)).annotate(
            _prod_rank=Case(
                When(product_id=product_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by("_prod_rank", "sort_order", "pk")
    else:
        qs = qs.filter(product__isnull=True).order_by("sort_order", "pk")

    effective_limit = (
        get_storefront_config().support_faq_max_items
        if limit is None
        else max(1, min(int(limit), MAX_SUPPORT_FAQ_ITEMS_LIMIT))
    )
    return list(qs[:effective_limit])


@dataclass(frozen=True, slots=True)
class ForcedJoinTargetItem:
    pk: int
    title: str
    kind: str
    chat_reference: str
    join_url: str

    @property
    def telegram_chat_id(self) -> int | str:
        ref = (self.chat_reference or "").strip()
        if ref.startswith("-") and ref[1:].isdecimal():
            return int(ref)
        return ref


@dataclass(frozen=True, slots=True)
class ActiveForcedJoinRules:
    prompt_message: str
    targets: tuple[ForcedJoinTargetItem, ...]


def get_active_forced_join_rules() -> ActiveForcedJoinRules:
    """Return active required channels & groups and prompt text in a single SQL round-trip."""
    gate_condition = (
        ~Exists(StorefrontSettings.objects.filter(pk=1, forced_join_enabled=False))
        if settings.FORCED_JOIN_ENABLED
        else Exists(StorefrontSettings.objects.filter(pk=1, forced_join_enabled=True))
    )
    rows = list(
        RequiredJoinTarget.objects.active()
        .filter(gate_condition)
        .annotate(
            custom_message=Subquery(
                StorefrontSettings.objects.filter(pk=1).values("forced_join_message")[:1],
                output_field=CharField(),
            )
        )
        .order_by(*RequiredJoinTarget._meta.ordering)
        .values("id", "title", "kind", "chat_reference", "join_url", "custom_message")
    )
    if not rows:
        return ActiveForcedJoinRules(prompt_message=DEFAULT_FORCED_JOIN_MESSAGE, targets=())
    prompt = (rows[0].get("custom_message") or "").strip() or DEFAULT_FORCED_JOIN_MESSAGE
    targets = tuple(
        ForcedJoinTargetItem(
            pk=int(r["id"]),
            title=r["title"],
            kind=r["kind"],
            chat_reference=r["chat_reference"],
            join_url=r["join_url"],
        )
        for r in rows
    )
    return ActiveForcedJoinRules(prompt_message=prompt, targets=targets)


def get_home_snapshot() -> HomeSnapshot:
    """Fetch storefront settings, featured products, and custom buttons in one SQL round-trip."""
    cfg_sql, cfg_params = (
        StorefrontSettings.objects.filter(pk=1).values(*_STOREFRONT_SETTINGS_FIELDS).query.sql_with_params()
    )
    prod_sql, prod_params = storefront_products().query.sql_with_params()
    btn_sql, btn_params = (
        get_active_storefront_buttons()
        .values("id", "label", "kind", "row", "sort_order", "url", "category_id")
        .query.sql_with_params()
    )
    query = (
        f"WITH cfg AS ({cfg_sql}), "
        f"prods AS ({prod_sql} LIMIT COALESCE((SELECT featured_products_limit FROM cfg), %s) + 1), "
        f"btns AS ({btn_sql}) "
        "SELECT "
        "(SELECT row_to_json(cfg) FROM cfg), "
        "COALESCE((SELECT json_agg(row_to_json(prods)) FROM prods), '[]'::json), "
        "COALESCE((SELECT json_agg(row_to_json(btns)) FROM btns), '[]'::json)"
    )
    with connection.cursor() as cursor:
        cursor.execute(query, (*cfg_params, *prod_params, DEFAULT_FEATURED_LIMIT, *btn_params))
        raw_cfg, raw_products, raw_buttons = cursor.fetchone()
    if isinstance(raw_cfg, str):
        raw_cfg = json.loads(raw_cfg)
    if isinstance(raw_products, str):
        raw_products = json.loads(raw_products)
    if isinstance(raw_buttons, str):
        raw_buttons = json.loads(raw_buttons)
    products = [
        StorefrontProductItem(
            pk=int(item["id"]),
            name=item["name"],
            available_count=int(item["available_count"]),
            first_plan_id=int(item["first_plan_id"]),
            last_plan_id=int(item["last_plan_id"]),
            plan_price=Decimal(str(item["plan_price"])),
            has_manual_plan=bool(item.get("has_manual_plan", False)),
            has_supplier_plan=bool(item.get("has_supplier_plan", False)),
            plan_usd_price=(
                Decimal(str(item["plan_usd_price"]))
                if item.get("plan_usd_price") is not None
                else None
            ),
        )
        for item in (raw_products or [])
    ]
    buttons = [
        StorefrontButtonItem(
            pk=int(item["id"]),
            label=item["label"],
            kind=item["kind"],
            row=int(item["row"]),
            url=item["url"] or "",
            category_id=int(item["category_id"]) if item["category_id"] is not None else None,
        )
        for item in (raw_buttons or [])
    ]
    return HomeSnapshot(config=_build_storefront_config(raw_cfg), products=products, buttons=buttons)


def get_sellable_categories():
    return Category.objects.sellable()


LOW_STOCK_LIMIT = 2


def plans_with_stock_totals(plans):
    return plans.annotate(**{
        f"{status}_total": Count("stock_units", filter=Q(stock_units__status=status))
        for status in (StockUnit.Status.AVAILABLE, StockUnit.Status.RESERVED, StockUnit.Status.SOLD)
    })


def low_stock_plans(threshold: int | None = None):
    if threshold is None:
        from orders.models import AdminAlertSettings

        limit_expr = Coalesce(
            Subquery(AdminAlertSettings.objects.filter(pk=1).values("low_stock_threshold")[:1]),
            Value(LOW_STOCK_LIMIT),
            output_field=IntegerField(),
        )
    else:
        limit_expr = int(threshold)
    return plans_with_stock_totals(
        ProductPlan.objects.sellable().filter(
            manual_fulfillment=False,
            supplier_provider__isnull=True,
        )
    ).filter(available_total__lte=limit_expr)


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
            available_count=Count("free_units"),
            first_plan_id=Min("plans__pk"),
            last_plan_id=Max("plans__pk"),
            plan_price=Min("plans__price"),
            plan_usd_price=Min("plans__usd_price"),
            has_manual_plan=Coalesce(
                BoolOr("plans__manual_fulfillment", filter=Q(plans__is_active=True)),
                Value(False),
                output_field=BooleanField(),
            ),
            has_supplier_plan=Coalesce(
                BoolOr(
                    "plans__supplier_provider__is_active",
                    filter=Q(plans__is_active=True, plans__supplier_provider__isnull=False),
                ),
                Value(False),
                output_field=BooleanField(),
            ),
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
    plans = _plans_with_stock().select_related("product__category", "supplier_provider").annotate(
        delivery_kinds=ArrayAgg(
            "free_units__kind", distinct=True, filter=Q(free_units__kind__isnull=False), default=[],
        ),
    )
    if product_id is not None:
        plans = plans.filter(product_id=product_id)
    return plans
