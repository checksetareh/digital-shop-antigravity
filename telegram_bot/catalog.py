"""Render the shared Django catalog as plain text and Telegram inline buttons."""

from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass
from decimal import Decimal
from struct import Struct

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from django.core.paginator import Page, Paginator
from django.core.signing import b62_decode, b62_encode

from catalog import selectors


PAGE_SIZE = 8
MAX_CALLBACK_BYTES = 64
MAX_MESSAGE_LENGTH = 4096
MAX_OBJECT_ID = (1 << 63) - 1
# A category selection has three IDs, two page numbers and a 12-digit toman price.
# Its 45 bytes become exactly 60 base64 characters, leaving four bytes for the prefix.
CATEGORY_SELECTION_PREFIX = "cat:"
_CATEGORY_SELECTION = Struct(">QQQQQ5s")
_PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


@dataclass(frozen=True, slots=True)
class CatalogMenu:
    text: str
    markup: InlineKeyboardMarkup


@dataclass(frozen=True, slots=True)
class StorePage:
    number: int = 1
    category_id: int | None = None

    def link(self, number=None):
        number = self.number if number is None else number
        if self.category_id is not None:
            return f"catalog:category:{self.category_id}:{number}"
        return "catalog:home" if number == 1 else f"catalog:home:{number}"

    def selection(self, product_id, plan_page=0, plan=None):
        if self.category_id is None:
            if plan is None:
                return _compact_link("P", product_id, self.number, plan_page)
            return _compact_link("S", product_id, plan.pk, self.number, plan_page, int(plan.price))
        packed = _CATEGORY_SELECTION.pack(
            self.category_id, product_id, plan.pk if plan else 0, self.number, plan_page,
            int(plan.price if plan else 0).to_bytes(5, "big"),
        )
        return CATEGORY_SELECTION_PREFIX + urlsafe_b64encode(packed).decode("ascii")


def _number(value: int | Decimal) -> str:
    formatted = format(value, ",d") if isinstance(value, int) else format(value, ",.0f")
    return formatted.translate(_PERSIAN_DIGITS)


def _text_length(text: str) -> int:
    # Telegram entities use UTF-16 offsets; this also bounds emoji-heavy text.
    return len(text.encode("utf-16-le")) // 2


def _shorten(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return text
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def _message(title: str, *sections: str, description: str = "") -> str:
    """Keep the selection and its current price ahead of long descriptions."""
    fixed = "\n\n".join(part for part in (title, *sections) if part)
    description = _shorten(
        description.strip(), MAX_MESSAGE_LENGTH - _text_length(fixed) - 2
    )
    text = "\n\n".join(part for part in (fixed, description) if part)
    return _shorten(text, MAX_MESSAGE_LENGTH)


def _button(text: str, callback: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback)


def _home_row(store):
    label = "بازگشت به محصولات دسته" if store.category_id else "بازگشت به محصولات فعال"
    return [_button(label, store.link())]


def _unavailable(text: str, store_page=StorePage()) -> CatalogMenu:
    if store_page.category_id and not selectors.get_sellable_categories().filter(pk=store_page.category_id).exists():
        store_page = StorePage()
    return CatalogMenu(text=text, markup=InlineKeyboardMarkup(inline_keyboard=[_home_row(store_page)]))


def _positive_integer(value: str) -> int | None:
    # Check length before int() to handle untrusted or corrupted callback data.
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if 0 < number <= MAX_OBJECT_ID else None


def _parse_legacy(data: str):
    """Public buttons from the category-first menu used decimal IDs."""
    parts = data.split(":")
    if len(parts) < 2 or parts[0] != "catalog":
        return None
    kind = parts[1]
    if kind == "home" and len(parts) in (2, 3):
        page = 1 if len(parts) == 2 else _positive_integer(parts[2])
        return (kind, None, page) if page is not None else None
    if kind not in ("category", "product", "plan") or len(parts) not in (3, 4):
        return None
    if kind == "plan" and len(parts) != 3:
        return None
    object_id = _positive_integer(parts[2])
    page = 1 if len(parts) == 3 else _positive_integer(parts[3])
    if object_id is None or page is None:
        return None
    return kind, object_id, page


def _page(queryset, requested_page: int):
    paginator = Paginator(queryset, PAGE_SIZE)
    if requested_page != 1:
        # Clamp stale buttons to the last remaining page.
        return paginator.get_page(requested_page)
    rows = list(queryset[:PAGE_SIZE])
    if len(rows) < PAGE_SIZE:
        return Paginator(rows, PAGE_SIZE).page(1)
    return Page(rows, 1, paginator)


def _pagination_rows(page, link):
    buttons = []
    if page.has_previous():
        buttons.append(_button("قبلی", link(page.previous_page_number())))
    if page.has_next():
        buttons.append(_button("بعدی", link(page.next_page_number())))
    return [buttons] if buttons else []


def _page_label(page) -> str:
    if page.paginator.num_pages <= 1:
        return ""
    return f"صفحهٔ {_number(page.number)} از {_number(page.paginator.num_pages)}"


def _compact_link(kind, *values):
    # Base62 keeps two BigAutoField IDs, two page numbers and a price within 64 ASCII bytes.
    return f"catalog:{kind}" + ".".join(b62_encode(value) for value in values)


def _home(page_number: int, category=None) -> CatalogMenu:
    products = selectors.get_sellable_products().select_related(None).only("name")
    if category is not None:
        products = products.filter(category_id=category.pk)
    page = _page(products, page_number)
    origin = StorePage(page.number, category.pk if category else None)
    rows = []
    for product in page.object_list:
        plans = product.sellable_plans
        if not plans:
            continue
        link = origin.selection(product.pk, plan=plans[0] if len(plans) == 1 else None)
        rows.append([_button(product.name, link)])
    prompt = "محصول مورد نظر را انتخاب کنید." if rows else "در حال حاضر محصول قابل فروشی موجود نیست."
    rows.extend(_pagination_rows(page, origin.link))
    rows.append([_button("تازه‌سازی ویترین", origin.link())])
    if category is not None:
        rows.append(_home_row(StorePage()))
    text = _message(category.name if category else "ویترین محصولات", prompt, _page_label(page))
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows))


def _summary(plan, store_page, plan_page, quoted_price=None):
    back = (
        [_button("بازگشت به پلن‌های محصول", store_page.selection(plan.product_id, plan_page))]
        if plan_page else _home_row(store_page)
    )
    changed = quoted_price is not None and plan.price != quoted_price
    text = _message(
        "خلاصهٔ انتخاب",
        f"محصول: {plan.product.name}\nپلن: {plan.name}",
        "قیمت این پلن تغییر کرده است." if changed else "",
        f"قیمت فعلی: {_number(plan.price)} تومان\nمدت اشتراک: {_number(plan.duration_days)} روز",
        description=plan.product.description,
    )
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=[back]))


def _available_plans(product_id, store_page):
    plans = selectors.get_sellable_plans(product_id=product_id)
    if store_page.category_id is not None:
        plans = plans.filter(product__category_id=store_page.category_id)
    return plans


def _product(product_id, store_page, plan_page=0, *, quoted_plan_id=None, quoted_price=None):
    # The plan selector also checks the current product and category, and joins both.
    page = _page(_available_plans(product_id, store_page), plan_page or 1)
    plans = list(page.object_list)
    if not plans:
        return _unavailable("این محصول اکنون برای فروش در دسترس نیست.", store_page)
    if not plan_page and page.paginator.count == 1:
        plan = plans[0]
        return _summary(plan, store_page, 0, quoted_price if quoted_plan_id == plan.pk else None)

    rows = []
    for plan in plans:
        label = f"{_number(plan.duration_days)} روز · {_number(plan.price)} تومان · {plan.name}"
        rows.append([_button(label, store_page.selection(product_id, page.number, plan))])
    rows.extend(_pagination_rows(page, lambda number: store_page.selection(product_id, number)))
    rows.append(_home_row(store_page))
    product = plans[0].product
    text = _message(product.name, "پلن مورد نظر را انتخاب کنید.", _page_label(page), description=product.description)
    return CatalogMenu(text, InlineKeyboardMarkup(inline_keyboard=rows))


def _plan(plan_id, store_page, plan_page, *, product_id=None, quoted_price=None):
    plans = _available_plans(product_id, store_page)
    plan = plans.filter(pk=plan_id).first()
    if plan is None:
        return _unavailable("این پلن یا محصول آن اکنون در دسترس نیست.", store_page)
    if plan_page is None:  # Older buttons did not carry their originating page.
        has_other_plans = plans.filter(product_id=plan.product_id).exclude(pk=plan.pk).exists()
        plan_page = 1 if has_other_plans else 0
    return _summary(plan, store_page, plan_page, quoted_price)


def _priced_selection(product_id, plan_id, origin, plan_page, price):
    if plan_page == 0:
        return _product(product_id, origin, quoted_plan_id=plan_id, quoted_price=price)
    return _plan(plan_id, origin, plan_page, product_id=product_id, quoted_price=price)


def _category_selection(payload):
    try:
        packed = b64decode(payload, altchars=b"-_", validate=True)
    except Base64Error:
        return None
    if len(packed) != _CATEGORY_SELECTION.size:
        return None
    category_id, product_id, plan_id, store_page, plan_page, price = _CATEGORY_SELECTION.unpack(packed)
    if not (category_id and product_id and store_page):
        return None
    if max(category_id, product_id, plan_id, store_page, plan_page) > MAX_OBJECT_ID:
        return None
    origin = StorePage(store_page, category_id)
    if plan_id == 0:
        return _product(product_id, origin, plan_page)
    return _priced_selection(product_id, plan_id, origin, plan_page, int.from_bytes(price, "big"))


def _compact_menu(payload):
    kind, fields = payload[0], payload[1:].split(".")
    if not all(field.isalnum() for field in fields):
        return None
    numbers = [b62_decode(field) for field in fields]
    if any(value > MAX_OBJECT_ID for value in numbers):
        return None
    if kind == "P" and len(numbers) == 3:
        product_id, store_page, plan_page = numbers
        if product_id and store_page:
            return _product(product_id, StorePage(store_page), plan_page)
    if kind == "S" and len(numbers) == 5:
        product_id, plan_id, store_page, plan_page, price = numbers
        if product_id and plan_id and store_page:
            return _priced_selection(product_id, plan_id, StorePage(store_page), plan_page, price)
    return None


def render_menu(data: str = "catalog:home") -> CatalogMenu:
    """Every button carries its return position. The catalog is authoritative on every click."""
    invalid = "این منو معتبر نیست. به ویترین برگردید."
    if not isinstance(data, str) or not data.isascii() or len(data) > MAX_CALLBACK_BYTES:
        return _unavailable(invalid)
    if data.startswith(CATEGORY_SELECTION_PREFIX):
        return _category_selection(data[len(CATEGORY_SELECTION_PREFIX):]) or _unavailable(invalid)
    if data.startswith(("catalog:P", "catalog:S")):
        return _compact_menu(data[len("catalog:"):]) or _unavailable(invalid)

    parsed = _parse_legacy(data)
    if parsed is None:
        return _unavailable(invalid)
    kind, object_id, page_number = parsed
    if kind == "category":
        category = selectors.get_sellable_categories().only("name").filter(pk=object_id).first()
        if category is None:
            return _unavailable("این دسته‌بندی اکنون در دسترس نیست.")
        return _home(page_number, category=category)
    if kind == "product":
        return _product(object_id, StorePage(), page_number if page_number > 1 else 0)
    if kind == "plan":
        return _plan(object_id, StorePage(), None)
    return _home(page_number)
