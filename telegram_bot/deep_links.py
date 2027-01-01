"""Product/Plan/Category deep-linking (`?start=plan_25`), channel post generator, and `@Bot` inline query search."""

from dataclasses import dataclass
import re

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    MessageEntity,
)
from django.db import connections
from django.db.models import CharField, Count, Func, Q, Value

from catalog.models import Category, Product, ProductPlan, StockUnit, TOMAN_UNIT
from catalog.selectors import (
    _CANONICAL,
    _LETTERS_DIGITS,
    _SPACING,
    get_storefront_config,
    normalize_product_search,
)
from orders.exchange_rates import format_usd_decimal, resolve_plan_toman_price
from orders.loyalty import ensure_customer_referral_code, get_loyalty_runtime_config
from orders.models import Customer
from .catalog import (
    CatalogMenu,
    HOME,
    HOME_LABEL,
    _button,
    _message,
    _number,
    _shorten,
    _text_length,
    resolve_product_banner,
)


_DEEP_LINK_WITH_REF_RE = re.compile(
    r"^(?P<kind>prod|product|plan|cat|category)_(?P<oid>[1-9][0-9]{0,12})(?:_ref_(?P<ref>[A-Za-z0-9]{4,24}))?$",
    re.IGNORECASE,
)
_REF_ONLY_RE = re.compile(r"^ref_(?P<ref>[A-Za-z0-9]{4,24})$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DeepLinkResolution:
    target_kind: str  # "home", "product", "plan", "category"
    object_id: int | None = None
    referral_code: str = ""

    @property
    def forced_join_resume_key(self) -> str:
        if self.target_kind == "product" and self.object_id:
            return f"prod:{self.object_id}"
        if self.target_kind == "plan" and self.object_id:
            return f"plan:{self.object_id}"
        if self.target_kind == "category" and self.object_id:
            return f"cat:{self.object_id}"
        return "home"


def parse_start_deep_link(raw_message_text: str | None) -> DeepLinkResolution:
    """Parse `/start <payload>` supporting `prod_<id>`, `plan_<id>`, `cat_<id>`, `ref_<code>`, and combined forms."""
    text = (raw_message_text or "").strip()
    if not text:
        return DeepLinkResolution("home")
    parts = text.split(maxsplit=1)
    if len(parts) < 2 or not parts[0].lower().startswith("/start"):
        return DeepLinkResolution("home")

    arg = parts[1].strip()
    m_ref = _REF_ONLY_RE.fullmatch(arg)
    if m_ref:
        return DeepLinkResolution("home", None, m_ref.group("ref").upper())

    m_dl = _DEEP_LINK_WITH_REF_RE.fullmatch(arg)
    if m_dl:
        raw_kind = m_dl.group("kind").lower()
        oid = int(m_dl.group("oid"))
        ref = (m_dl.group("ref") or "").upper()
        if raw_kind in ("prod", "product"):
            norm_kind = "product"
        elif raw_kind == "plan":
            norm_kind = "plan"
        else:
            norm_kind = "category"
        return DeepLinkResolution(norm_kind, oid, ref)

    return DeepLinkResolution("home")


def resolve_deep_link_catalog_callback_sync(resolution: DeepLinkResolution) -> tuple[str, str]:
    """
    Map a parsed `DeepLinkResolution` (or forced-join resume key) to a live `catalog:...` callback
    and an optional fallback notice if the linked item was archived or disabled.
    """
    if resolution.target_kind == "home" or not resolution.object_id:
        return HOME, ""
    cfg = get_storefront_config()
    if not cfg.deep_linking_enabled:
        return HOME, ""

    if resolution.target_kind == "plan":
        plan = ProductPlan.objects.sellable().filter(pk=resolution.object_id).only("id").first()
        if plan is not None:
            return f"catalog:plan:{plan.pk}", ""
        return HOME, "⚠️ پلن مورد نظر در حال حاضر فعال یا قابل فروش نیست."

    if resolution.target_kind == "product":
        sellable_plans = list(
            ProductPlan.objects.sellable()
            .filter(product_id=resolution.object_id)
            .order_by("sort_order", "price", "pk")
            .values_list("pk", flat=True)[:2]
        )
        if len(sellable_plans) == 1:
            return f"catalog:plan:{sellable_plans[0]}", ""
        if len(sellable_plans) > 1:
            return f"catalog:product:{resolution.object_id}", ""
        return HOME, "⚠️ محصول مورد نظر در حال حاضر فعال یا قابل فروش نیست."

    if resolution.target_kind == "category":
        cat = Category.objects.sellable().filter(pk=resolution.object_id).only("id").first()
        if cat is not None:
            return f"catalog:category:{cat.pk}", ""
        return HOME, "⚠️ دسته‌بندی مورد نظر در حال حاضر فعال نیست."

    return HOME, ""


def build_bot_deep_link_url(
    bot_username: str,
    *,
    kind: str,
    object_id: int,
    referral_code: str = "",
) -> str:
    uname = (bot_username or "").strip().lstrip("@")
    prefix_map = {"product": "prod", "plan": "plan", "category": "cat"}
    short_k = prefix_map.get(kind, kind)
    payload = f"{short_k}_{int(object_id)}"
    if referral_code:
        payload += f"_ref_{referral_code.strip().upper()}"
    if not uname:
        return f"/start {payload}"
    return f"https://t.me/{uname}?start={payload}"


def render_admin_plan_channel_links_menu(plan_id: int, *, bot_username: str) -> CatalogMenu:
    """Show copy-ready product & plan deep-links + 1-click ready-to-forward channel post button."""
    plan = ProductPlan.objects.select_related("product__category").filter(pk=plan_id).first()
    if plan is None:
        return CatalogMenu("⚠️ پلن یافت نشد.", InlineKeyboardMarkup(inline_keyboard=[[_button(HOME_LABEL, HOME)]]))

    prod = plan.product
    plan_url = build_bot_deep_link_url(bot_username, kind="plan", object_id=plan.pk)
    prod_url = build_bot_deep_link_url(bot_username, kind="product", object_id=prod.pk)
    cat_url = build_bot_deep_link_url(bot_username, kind="category", object_id=prod.category_id)

    title = f"🔗 لینک‌های مستقیم خرید کانال · {_shorten(prod.name, 26)}"
    hint_uname = (
        ""
        if bot_username
        else "\n⚠️ نکته: TELEGRAM_BOT_USERNAME در تنظیمات خالی است؛ هنگام اتصال زنده به تلگرام، لینک کامل https://t.me/... خودکار ساخته می‌شود."
    )
    eff_tmn = resolve_plan_toman_price(plan)
    usd_part = f" · {format_usd_decimal(plan.usd_price, include_persian_unit=False)}" if plan.usd_price is not None else ""
    body = (
        f"محصول · {prod.name}\n"
        f"پلن · {plan.name} ({_number(plan.duration_days)} روز — {_number(eff_tmn)} {TOMAN_UNIT}{usd_part})\n\n"
        f"🎯 لینک مستقیم ورود به همین پلن:\n{plan_url}\n\n"
        f"🛍️ لینک مستقیم صفحهٔ این محصول:\n{prod_url}\n\n"
        f"📂 لینک مستقیم دسته‌بندی ({prod.category.name}):\n{cat_url}"
        f"{hint_uname}"
    )

    rows: list[list[InlineKeyboardButton]] = []
    if bot_username:
        rows.append([
            InlineKeyboardButton(
                text="📢 ارسال پست تبلیغاتی آمادهٔ فوروارد در کانال",
                callback_data=f"catalog:adm:stk:post:{plan.pk}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="↩️ بازگشت به مدیریت پلن", callback_data=f"catalog:adm:stk:pv:{plan.pk}"),
        _button(HOME_LABEL, HOME),
    ])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def build_channel_promotional_post_sync(plan_id: int, *, bot_username: str) -> CatalogMenu | None:
    """Build a clean customer-facing promotional card (with optional banner photo) ready to forward to a channel."""
    plan = (
        ProductPlan.objects.select_related("product")
        .annotate(
            avail_cnt=Count(
                "stock_units",
                filter=Q(stock_units__status=StockUnit.Status.AVAILABLE),
            )
        )
        .filter(pk=plan_id)
        .first()
    )
    if plan is None or not bot_username:
        return None
    prod = plan.product
    cfg = get_storefront_config()
    plan_url = build_bot_deep_link_url(bot_username, kind="plan", object_id=plan.pk)

    if plan.supplier_provider_id or not plan.manual_fulfillment:
        delivery_line = "⚡ تحویل: آنی و خودکار بلافاصله پس از پرداخت"
    else:
        delivery_line = "👨‍💻 تحویل: فعال‌سازی اختصاصی توسط تیم پشتیبانی"

    eff_tmn = resolve_plan_toman_price(plan)
    lines = [
        f"🔥 {prod.name} — {plan.name}",
    ]
    if (prod.description or "").strip():
        lines.extend(["", prod.description.strip()[:550]])
    lines.extend([
        "",
        f"⏱️ مدت اعتبار · {_number(plan.duration_days)} روز",
        *(
            [f"💵 قیمت دلاری (کریپتو) · {format_usd_decimal(plan.usd_price)}"]
            if plan.usd_price is not None
            else []
        ),
        f"💳 قیمت تومانی · {_number(eff_tmn)} {TOMAN_UNIT}",
        delivery_line,
        f"🏪 {cfg.store_name}",
    ])
    text = "\n".join(lines)
    btn_price_lbl = (
        f"{format_usd_decimal(plan.usd_price, include_persian_unit=False)} / {_number(eff_tmn)} {TOMAN_UNIT}"
        if plan.usd_price is not None
        else f"{_number(eff_tmn)} {TOMAN_UNIT}"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🛒 خرید فوری از ربات ({btn_price_lbl})", url=plan_url)]
        ]
    )

    photo_banner = resolve_product_banner(prod)
    bold = MessageEntity(type="bold", offset=0, length=_text_length(lines[0]))
    return CatalogMenu(text, markup, [bold], photo=photo_banner)


def build_inline_query_results_sync(
    *,
    raw_query: str,
    sender_telegram_id: int | None,
    bot_username: str,
    limit: int = 20,
) -> list[InlineQueryResultArticle]:
    """Build `@BotUsername <query>` inline share cards with automatic referral deep-links."""
    cfg = get_storefront_config()
    if not cfg.inline_mode_enabled or cfg.maintenance_mode_enabled or not bot_username:
        return []

    ref_code = ""
    loyalty_cfg = get_loyalty_runtime_config()
    if loyalty_cfg.referral_enabled and type(sender_telegram_id) is int and sender_telegram_id > 0:
        sender_cust = Customer.objects.filter(telegram_id=sender_telegram_id).first()
        if sender_cust is not None and not sender_cust.is_currently_banned():
            ref_code = ensure_customer_referral_code(sender_cust)

    qs = (
        ProductPlan.objects.sellable()
        .select_related("product__category")
        .annotate(
            avail_cnt=Count(
                "stock_units",
                filter=Q(stock_units__status=StockUnit.Status.AVAILABLE),
            )
        )
    )
    term = normalize_product_search(raw_query or "")
    if term:
        tr_from = Value(_LETTERS_DIGITS + _SPACING)
        tr_to = Value(_CANONICAL)
        qs = qs.alias(
            norm_prod=Func("product__name", tr_from, tr_to, function="TRANSLATE", output_field=CharField()),
            norm_plan=Func("name", tr_from, tr_to, function="TRANSLATE", output_field=CharField()),
            norm_cat=Func("product__category__name", tr_from, tr_to, function="TRANSLATE", output_field=CharField()),
        ).filter(
            Q(norm_prod__icontains=term)
            | Q(norm_plan__icontains=term)
            | Q(norm_cat__icontains=term)
            | Q(product__description__icontains=(raw_query or "").strip())
        )
    plans = list(qs.order_by("product__sort_order", "sort_order", "price", "pk")[: max(1, min(int(limit), 30))])

    results: list[InlineQueryResultArticle] = []
    for plan in plans:
        prod = plan.product
        is_ready = bool(plan.manual_fulfillment or plan.supplier_provider_id or plan.avail_cnt > 0)
        avail_lbl = (
            "⚡ تحویل آنی"
            if (plan.supplier_provider_id or (not plan.manual_fulfillment and plan.avail_cnt > 0))
            else ("👨‍💻 تحویل اپراتور" if plan.manual_fulfillment else "🔔 ناموجود (خبرم کن)")
        )
        url = build_bot_deep_link_url(
            bot_username,
            kind="plan",
            object_id=plan.pk,
            referral_code=ref_code,
        )
        eff_tmn = resolve_plan_toman_price(plan)
        usd_tag = f"{format_usd_decimal(plan.usd_price, include_persian_unit=False)} / " if plan.usd_price is not None else ""
        title = f"{prod.name} — {plan.name}"
        desc = f"{usd_tag}{_number(eff_tmn)} {TOMAN_UNIT} · {_number(plan.duration_days)} روز · {avail_lbl}"

        msg_lines = [
            f"🛍️ {prod.name} — {plan.name}",
        ]
        if (prod.description or "").strip():
            msg_lines.append(_shorten(prod.description.strip(), 260))
        msg_lines.extend([
            f"⏱️ مدت · {_number(plan.duration_days)} روز",
            *(
                [f"💵 قیمت دلاری (کریپتو) · {format_usd_decimal(plan.usd_price)}"]
                if plan.usd_price is not None
                else []
            ),
            f"💳 قیمت · {_number(eff_tmn)} {TOMAN_UNIT} ({avail_lbl})",
            f"🏪 {cfg.store_name}",
        ])
        btn_lbl = (
            f"🛒 مشاهده و خرید فوری ({usd_tag}{_number(eff_tmn)} {TOMAN_UNIT})"
            if is_ready
            else "🔔 مشاهده در ربات (موجود شد خبرم کن)"
        )
        results.append(
            InlineQueryResultArticle(
                id=f"plan-{plan.pk}",
                title=_shorten(title, 64),
                description=_shorten(desc, 96),
                input_message_content=InputTextMessageContent(
                    message_text="\n".join(msg_lines),
                    parse_mode=None,
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=btn_lbl, url=url)]]
                ),
            )
        )
    return results
