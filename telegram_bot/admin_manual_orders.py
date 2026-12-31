"""In-bot Telegram operator panel (/manual & /admin) for fulfilling manual orders & defining manual plans."""

from decimal import Decimal
from uuid import uuid4

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils.text import slugify

from catalog.models import Category, DEFAULT_CUSTOMER_INPUT_PROMPT, Product, ProductPlan, TOMAN_UNIT
from orders.manual_fulfillment import (
    complete_manual_order_delivery,
    refund_manual_order_to_wallet,
    waiting_manual_orders,
)
from orders.bot_permissions import ROLE_PERMISSION_DENIED_NOTICE, SCOPE_STOCK, has_bot_permission
from orders.models import Order
from .catalog import CatalogMenu, HOME, HOME_LABEL, _button, _date, _message, _number, _shorten, _text_length


MANUAL_ADMIN_PREFIX = "catalog:adm:mn:"
OPEN_MANUAL_HUB = MANUAL_ADMIN_PREFIX + "open"
QUEUE_PAGE_PREFIX = MANUAL_ADMIN_PREFIX + "q:"
VIEW_ORDER_PREFIX = MANUAL_ADMIN_PREFIX + "v:"
DELIVER_ASK_PREFIX = MANUAL_ADMIN_PREFIX + "dlv:"
REFUND_ASK_PREFIX = MANUAL_ADMIN_PREFIX + "ref:"

NEW_PLAN_START = MANUAL_ADMIN_PREFIX + "np:start"
PICK_CAT_PREFIX = MANUAL_ADMIN_PREFIX + "np:cat:"
ASK_NEW_CAT = MANUAL_ADMIN_PREFIX + "np:ncat"
PICK_PROD_PREFIX = MANUAL_ADMIN_PREFIX + "np:prd:"
ASK_NEW_PROD_PREFIX = MANUAL_ADMIN_PREFIX + "np:nprd:"
MODE_WITH_INPUT = MANUAL_ADMIN_PREFIX + "np:m:in"
MODE_NO_INPUT = MANUAL_ADMIN_PREFIX + "np:m:no"

STATE_TTL = 3600
QUEUE_PAGE_SIZE = 6
_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩,٬_", "01234567890123456789   ")


def pending_input_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-manual:input:{bot_id}:{chat_id}"


def draft_plan_key(bot_id: int, chat_id: int) -> str:
    return f"store-admin-manual:draft:{bot_id}:{chat_id}"


def clear_pending_input(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))


def clear_all_state(bot_id: int, chat_id: int) -> None:
    cache.delete(pending_input_key(bot_id, chat_id))
    cache.delete(draft_plan_key(bot_id, chat_id))


def _unique_slug(model_cls, raw_name: str, fallback_prefix: str) -> str:
    base = slugify(raw_name, allow_unicode=True).strip("-") or f"{fallback_prefix}-{uuid4().hex[:8]}"
    base = base[:140]
    candidate = base
    idx = 2
    while model_cls.objects.filter(slug=candidate).exists():
        candidate = f"{base}-{idx}"
        idx += 1
    return candidate


def render_manual_admin_hub(*, page_num: int = 1, notice: str = "", can_create_plans: bool = True) -> CatalogMenu:
    qs = waiting_manual_orders()
    total_waiting = qs.count()
    max_page = max(1, (total_waiting + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE)
    page = min(max(1, page_num), max_page)
    offset = (page - 1) * QUEUE_PAGE_SIZE
    orders = list(qs[offset: offset + QUEUE_PAGE_SIZE])

    manual_plans_cnt = ProductPlan.objects.filter(is_active=True, manual_fulfillment=True).count()
    title = "👨‍💻 محصولات تحویل دستی و صف سفارش‌های اپراتور"

    summary = (
        f"• سفارش‌های منتظر انجام اپراتور · {_number(total_waiting)} سفارش\n"
        f"• پلن‌های فعال تحویل دستی در فروشگاه · {_number(manual_plans_cnt)} پلن"
    )
    sections = [summary]
    rows: list[list[InlineKeyboardButton]] = []
    if can_create_plans:
        rows.append([InlineKeyboardButton(text="➕ تعریف محصول / پلن تحویل دستی جدید", callback_data=NEW_PLAN_START)])

    if orders:
        list_lines = ["📋 سفارش‌های پرداخت‌شدهٔ منتظر اقدام شما:"]
        for idx, ord_obj in enumerate(orders, start=offset + 1):
            cust_name = _shorten(" ".join(ord_obj.customer.display_name.split()), 22)
            prod_lbl = _shorten(f"{ord_obj.product_name} ({ord_obj.plan_name})", 30)
            qty_lbl = f" × {_number(ord_obj.quantity)}" if ord_obj.quantity > 1 else ""
            input_hint = f"\n   📝 {_shorten(ord_obj.customer_input, 45)}" if ord_obj.customer_input else ""
            list_lines.append(
                f"{_number(idx)}. #{ord_obj.number[:10]}… · {prod_lbl}{qty_lbl} · {_number(ord_obj.amount)} {ord_obj.unit}\n"
                f"   👤 {cust_name}{input_hint}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"👨‍💻 بررسی و تحویل #{ord_obj.number[:8]} ({cust_name})",
                        callback_data=f"{VIEW_ORDER_PREFIX}{ord_obj.pk}",
                    )
                ]
            )
        sections.append("\n".join(list_lines))
        nav_btns = []
        if page > 1:
            nav_btns.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"{QUEUE_PAGE_PREFIX}{page - 1}"))
        if page < max_page:
            nav_btns.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"{QUEUE_PAGE_PREFIX}{page + 1}"))
        if nav_btns:
            rows.append(nav_btns)
    else:
        sections.append("✅ در حال حاضر هیچ سفارش تحویل دستی منتظر انجامی وجود ندارد.")

    rows.append(
        [
            InlineKeyboardButton(text="⚙️ بازگشت به پنل مدیریت", callback_data="catalog:adm:open"),
            _button(HOME_LABEL, HOME),
        ]
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def render_manual_order_detail(order_id: int, *, notice: str = "") -> CatalogMenu:
    order = Order.objects.select_related("customer").filter(pk=order_id, is_manual_fulfillment=True).first()
    if order is None:
        return render_manual_admin_hub(notice="⚠️ سفارش مورد نظر یافت نشد.")

    buyer = order.customer
    buyer_txt = f"{' '.join(buyer.display_name.split())}" + (f" (@{buyer.username})" if buyer.username else "")
    title = "👨‍💻 جزئیات و اقدام سفارش تحویل دستی"
    details = [
        f"شمارهٔ سفارش · {order.number}",
        f"تاریخ ثبت · {_date(order.placed_at)}",
        f"مشتری · {buyer_txt} [{buyer.telegram_id}]",
        f"محصول · {' '.join(order.product_name.split())}",
        f"پلن · {' '.join(order.plan_name.split())} ({_number(order.duration_days)} روز)",
        *( [f"تعداد درخواستی · {_number(order.quantity)} عدد"] if order.quantity > 1 else [] ),
        f"مبلغ پرداخت‌شده · {_number(order.amount)} {order.unit}",
        f"وضعیت فعلی · {order.get_manual_fulfillment_status_display()}",
    ]
    sections = ["\n".join(details)]
    if order.customer_input:
        prompt_lbl = order.customer_input_prompt_snapshot or "مشخصات اکانت ارسالی مشتری"
        sections.append(f"📝 {prompt_lbl}:\n{order.customer_input}")
    if order.manual_delivery_note:
        sections.append(f"📌 پیام/یادداشت ثبت‌شدهٔ اپراتور:\n{order.manual_delivery_note}")

    rows: list[list[InlineKeyboardButton]] = []
    if order.status == Order.Status.CONFIRMED and order.manual_fulfillment_status != Order.ManualFulfillmentStatus.REFUNDED:
        deliver_lbl = (
            "🔄 بروزرسانی و ارسال مجدد پیام تحویل"
            if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.DELIVERED
            else "✅ ثبت تکمیل و ارسال تحویل به مشتری"
        )
        rows.append([InlineKeyboardButton(text=deliver_lbl, callback_data=f"{DELIVER_ASK_PREFIX}{order.pk}")])
        if order.manual_fulfillment_status == Order.ManualFulfillmentStatus.WAITING_OPERATOR:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="↩️ لغو سفارش و بازگشت وجه به کیف‌پول مشتری",
                        callback_data=f"{REFUND_ASK_PREFIX}{order.pk}",
                    )
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(text="↩️ فهرست سفارش‌های دستی", callback_data=OPEN_MANUAL_HUB),
            _button(HOME_LABEL, HOME),
        ]
    )
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, notice, *sections), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_prompt(*, title: str, prompt: str, cancel_cb: str = OPEN_MANUAL_HUB, error_notice: str = "") -> CatalogMenu:
    body = f"⚠️ {error_notice}\n\n{prompt}" if error_notice else prompt
    rows = [[InlineKeyboardButton(text="↩️ انصراف و بازگشت", callback_data=cancel_cb), _button(HOME_LABEL, HOME)]]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, body), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _render_category_picker() -> CatalogMenu:
    cats = list(Category.objects.order_by("sort_order", "pk")[:16])
    title = "➕ گام ۱ از ۴ · انتخاب دسته‌بندی محصول تحویل دستی"
    rows = [
        [InlineKeyboardButton(text="➕ ساخت دسته‌بندی جدید…", callback_data=ASK_NEW_CAT)],
    ]
    for cat in cats:
        st = "" if cat.is_active else " (بایگانی)"
        rows.append(
            [InlineKeyboardButton(text=f"🗂️ {_shorten(cat.name, 34)}{st}", callback_data=f"{PICK_CAT_PREFIX}{cat.pk}")]
        )
    rows.append([InlineKeyboardButton(text="↩️ انصراف", callback_data=OPEN_MANUAL_HUB), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, "دسته‌بندی مورد نظر را انتخاب کنید یا دسته‌بندی تازه‌ای بسازید:"),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_product_picker(category: Category) -> CatalogMenu:
    prods = list(Product.objects.filter(category=category).order_by("sort_order", "pk")[:16])
    title = f"➕ گام ۲ از ۴ · انتخاب محصول در «{_shorten(category.name, 30)}»"
    rows = [
        [InlineKeyboardButton(text="➕ ساخت محصول جدید در این دسته…", callback_data=f"{ASK_NEW_PROD_PREFIX}{category.pk}")],
    ]
    for prd in prods:
        st = "" if prd.is_active else " (بایگانی)"
        rows.append(
            [InlineKeyboardButton(text=f"📦 {_shorten(prd.name, 34)}{st}", callback_data=f"{PICK_PROD_PREFIX}{prd.pk}")]
        )
    rows.append([InlineKeyboardButton(text="↩️ تغییر دسته‌بندی", callback_data=NEW_PLAN_START), _button(HOME_LABEL, HOME)])
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(
        _message(title, "یک محصول موجود را انتخاب کنید تا پلن تحویل دستی به آن اضافه شود، یا محصول جدید بسازید:"),
        InlineKeyboardMarkup(inline_keyboard=rows),
        [bold],
    )


def _render_mode_picker(product: Product) -> CatalogMenu:
    title = f"➕ گام ۳ از ۴ · نحوهٔ دریافت اطلاعات برای «{_shorten(product.name, 30)}»"
    prompt = "آیا در این پلن لازم است هنگام خرید از مشتری اطلاعات اکانت (مثل ایمیل، یوزرنیم یا شماره) گرفته شود؟"
    rows = [
        [InlineKeyboardButton(text="📝 بله — دریافت مشخصات اکانت از مشتری هنگام خرید", callback_data=MODE_WITH_INPUT)],
        [InlineKeyboardButton(text="👨‍💻 خیر — فقط تحویل دستی توسط اپراتور (بدون سؤال از مشتری)", callback_data=MODE_NO_INPUT)],
        [InlineKeyboardButton(text="↩️ انصراف", callback_data=OPEN_MANUAL_HUB), _button(HOME_LABEL, HOME)],
    ]
    bold = MessageEntity(type="bold", offset=0, length=_text_length(title))
    return CatalogMenu(_message(title, prompt), InlineKeyboardMarkup(inline_keyboard=rows), [bold])


def _plan_spec_prompt_text(*, product_name: str, requires_input: bool) -> tuple[str, str]:
    title = f"➕ گام ۴ از ۴ · مشخصات پلن برای «{_shorten(product_name, 28)}»"
    if requires_input:
        prompt = (
            "مشخصات پلن را در ۳ یا ۴ خط به ترتیب زیر ارسال کنید:\n\n"
            "خط ۱: نام پلن (مثلاً: یک‌ماهه فعال‌سازی روی ایمیل شما)\n"
            "خط ۲: قیمت به تومان (مثلاً: 450000)\n"
            "خط ۳: مدت اشتراک به روز (مثلاً: 30)\n"
            "خط ۴ (اختیاری): متن درخواستی از مشتری (مثلاً: ایمیل اکانت ChatGPT خود را وارد کنید)"
        )
    else:
        prompt = (
            "مشخصات پلن را در ۳ خط به ترتیب زیر ارسال کنید:\n\n"
            "خط ۱: نام پلن (مثلاً: اکانت اختصاصی یک‌ماهه تحویل اپراتور)\n"
            "خط ۲: قیمت به تومان (مثلاً: 450000)\n"
            "خط ۳: مدت اشتراک به روز (مثلاً: 30)"
        )
    return title, prompt


def handle_admin_manual_callback(
    data: str,
    *,
    bot_id: int,
    chat_id: int,
    message_id: int,
    viewer_telegram_id: int | None = None,
) -> CatalogMenu:
    can_create_plans = (
        True
        if viewer_telegram_id is None
        else has_bot_permission(viewer_telegram_id, SCOPE_STOCK)
    )
    if data == OPEN_MANUAL_HUB:
        clear_all_state(bot_id, chat_id)
        return render_manual_admin_hub(can_create_plans=can_create_plans)

    if data.startswith(QUEUE_PAGE_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_p = data[len(QUEUE_PAGE_PREFIX):]
        p_num = int(raw_p) if raw_p.isascii() and raw_p.isdecimal() else 1
        return render_manual_admin_hub(page_num=p_num, can_create_plans=can_create_plans)

    if data.startswith(VIEW_ORDER_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(VIEW_ORDER_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_manual_admin_hub()
        return render_manual_order_detail(int(raw_id))

    if data.startswith(DELIVER_ASK_PREFIX):
        raw_id = data[len(DELIVER_ASK_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_manual_admin_hub()
        oid = int(raw_id)
        order = Order.objects.filter(pk=oid, is_manual_fulfillment=True).first()
        if order is None:
            return render_manual_admin_hub(notice="⚠️ سفارش یافت نشد.")
        cache.set(pending_input_key(bot_id, chat_id), (f"deliver:{oid}", message_id), STATE_TTL)
        cust_in = f"\n📝 مشخصات ارسالی مشتری:\n{order.customer_input}\n" if order.customer_input else ""
        return _render_prompt(
            title=f"✅ ارسال پیام تکمیل سفارش #{order.number[:8]}",
            prompt=(
                f"محصول · {order.product_name} — {order.plan_name}{cust_in}\n"
                f"متن نهایی تحویل (اطلاعات اکانت، تأیید فعال‌سازی یا راهنما) را بنویسید و ارسال کنید؛ "
                f"این متن بلافاصله در گفت‌وگوی خصوصی مشتری ارسال می‌شود:"
            ),
            cancel_cb=f"{VIEW_ORDER_PREFIX}{oid}",
        )

    if data.startswith(REFUND_ASK_PREFIX):
        raw_id = data[len(REFUND_ASK_PREFIX):]
        if not (raw_id.isascii() and raw_id.isdecimal()):
            return render_manual_admin_hub()
        oid = int(raw_id)
        order = Order.objects.filter(pk=oid, is_manual_fulfillment=True).first()
        if order is None:
            return render_manual_admin_hub(notice="⚠️ سفارش یافت نشد.")
        cache.set(pending_input_key(bot_id, chat_id), (f"refund:{oid}", message_id), STATE_TTL)
        return _render_prompt(
            title=f"↩️ لغو و بازگشت وجه سفارش #{order.number[:8]}",
            prompt=(
                f"علت لغو سفارش را در یک خط بنویسید (مثلاً: ایمیل واردشده دارای اشتراک فعال است).\n\n"
                f"با ارسال این پیام، مبلغ {_number(order.amount)} {order.unit} به‌طور کامل به کیف‌پول مشتری در ربات برمی‌گردد و به او اطلاع داده می‌شود:"
            ),
            cancel_cb=f"{VIEW_ORDER_PREFIX}{oid}",
        )

    if data in (NEW_PLAN_START, ASK_NEW_CAT, MODE_WITH_INPUT, MODE_NO_INPUT) or data.startswith((
        PICK_CAT_PREFIX,
        ASK_NEW_PROD_PREFIX,
        PICK_PROD_PREFIX,
    )):
        if not can_create_plans:
            clear_all_state(bot_id, chat_id)
            return render_manual_admin_hub(notice=ROLE_PERMISSION_DENIED_NOTICE, can_create_plans=False)

    if data == NEW_PLAN_START:
        clear_all_state(bot_id, chat_id)
        return _render_category_picker()

    if data == ASK_NEW_CAT:
        cache.set(pending_input_key(bot_id, chat_id), ("new_cat", message_id), STATE_TTL)
        return _render_prompt(
            title="➕ ساخت دسته‌بندی جدید",
            prompt="نام دسته‌بندی جدید (مثلاً: اشتراک‌های فعال‌سازی روی ایمیل شخصی) را ارسال کنید:",
            cancel_cb=NEW_PLAN_START,
        )

    if data.startswith(PICK_CAT_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(PICK_CAT_PREFIX):]
        cat = Category.objects.filter(pk=int(raw_id)).first() if raw_id.isascii() and raw_id.isdecimal() else None
        if cat is None:
            return _render_category_picker()
        return _render_product_picker(cat)

    if data.startswith(ASK_NEW_PROD_PREFIX):
        raw_id = data[len(ASK_NEW_PROD_PREFIX):]
        cat = Category.objects.filter(pk=int(raw_id)).first() if raw_id.isascii() and raw_id.isdecimal() else None
        if cat is None:
            return _render_category_picker()
        cache.set(pending_input_key(bot_id, chat_id), (f"new_prod:{cat.pk}", message_id), STATE_TTL)
        return _render_prompt(
            title=f"➕ ساخت محصول جدید در «{_shorten(cat.name, 26)}»",
            prompt=(
                "نام محصول جدید (و در صورت تمایل توضیحات آن در خط دوم) را ارسال کنید:\n\n"
                "مثال:\n"
                "اکانت ChatGPT Plus شخصی\n"
                "فعال‌سازی قانونی روی ایمیل شخصی شما"
            ),
            cancel_cb=f"{PICK_CAT_PREFIX}{cat.pk}",
        )

    if data.startswith(PICK_PROD_PREFIX):
        clear_pending_input(bot_id, chat_id)
        raw_id = data[len(PICK_PROD_PREFIX):]
        prd = Product.objects.filter(pk=int(raw_id)).first() if raw_id.isascii() and raw_id.isdecimal() else None
        if prd is None:
            return _render_category_picker()
        cache.set(draft_plan_key(bot_id, chat_id), {"product_id": prd.pk, "product_name": prd.name}, STATE_TTL)
        return _render_mode_picker(prd)

    if data in (MODE_WITH_INPUT, MODE_NO_INPUT):
        draft = cache.get(draft_plan_key(bot_id, chat_id))
        if not draft or not draft.get("product_id"):
            return _render_category_picker()
        req_in = data == MODE_WITH_INPUT
        draft["requires_input"] = req_in
        cache.set(draft_plan_key(bot_id, chat_id), draft, STATE_TTL)
        cache.set(pending_input_key(bot_id, chat_id), ("plan_spec", message_id), STATE_TTL)
        title, prompt = _plan_spec_prompt_text(product_name=draft["product_name"], requires_input=req_in)
        return _render_prompt(title=title, prompt=prompt, cancel_cb=f"{PICK_PROD_PREFIX}{draft['product_id']}")

    return render_manual_admin_hub(can_create_plans=can_create_plans)


def apply_typed_admin_manual_input(
    raw_text: str,
    *,
    pending_state: tuple,
    bot_id: int,
    chat_id: int,
) -> tuple[CatalogMenu, str]:
    """Return (CatalogMenu, side_effect) where side_effect in ('', 'delivered', 'refunded')."""
    mode, _target_msg_id = pending_state

    if mode.startswith("deliver:"):
        oid = int(mode.split(":", 1)[1])
        try:
            order = complete_manual_order_delivery(order_id=oid, delivery_note=raw_text)
        except ValidationError as exc:
            return (
                _render_prompt(
                    title="✅ ارسال پیام تکمیل سفارش",
                    prompt="متن معتبر تحویل (۱ تا ۳٬۵۰۰ نویسه) را وارد کنید:",
                    cancel_cb=f"{VIEW_ORDER_PREFIX}{oid}",
                    error_notice=" ".join(exc.messages),
                ),
                "",
            )
        clear_pending_input(bot_id, chat_id)
        return (
            render_manual_order_detail(
                order.pk,
                notice="✅ تکمیل سفارش ثبت شد و پیام تحویل برای مشتری ارسال گردید.",
            ),
            "delivered",
        )

    if mode.startswith("refund:"):
        oid = int(mode.split(":", 1)[1])
        try:
            order = refund_manual_order_to_wallet(order_id=oid, reason=raw_text)
        except ValidationError as exc:
            return (
                _render_prompt(
                    title="↩️ لغو و بازگشت وجه سفارش",
                    prompt="علت لغو سفارش (۱ تا ۵۰۰ نویسه) را بنویسید:",
                    cancel_cb=f"{VIEW_ORDER_PREFIX}{oid}",
                    error_notice=" ".join(exc.messages),
                ),
                "",
            )
        clear_pending_input(bot_id, chat_id)
        return (
            render_manual_order_detail(
                order.pk,
                notice=f"↩️ سفارش لغو شد و مبلغ {_number(order.amount)} {order.unit} به کیف‌پول مشتری برگشت.",
            ),
            "refunded",
        )

    if mode == "new_cat":
        name = " ".join((raw_text or "").split())
        if not name or len(name) > 150:
            return (
                _render_prompt(
                    title="➕ ساخت دسته‌بندی جدید",
                    prompt="نام معتبر دسته‌بندی (۱ تا ۱۵۰ نویسه) را ارسال کنید:",
                    cancel_cb=NEW_PLAN_START,
                    error_notice="نام دسته‌بندی نامعتبر است.",
                ),
                "",
            )
        with transaction.atomic():
            last_ord = Category.objects.aggregate(m=models.Max("sort_order"))["m"]
            cat = Category(
                name=name,
                slug=_unique_slug(Category, name, "cat"),
                is_active=True,
                sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
            )
            cat.full_clean()
            cat.save()
        clear_pending_input(bot_id, chat_id)
        return _render_product_picker(cat), ""

    if mode.startswith("new_prod:"):
        cat_id = int(mode.split(":", 1)[1])
        cat = Category.objects.filter(pk=cat_id).first()
        if cat is None:
            clear_all_state(bot_id, chat_id)
            return _render_category_picker(), ""
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if not lines or len(lines[0]) > 200:
            return (
                _render_prompt(
                    title=f"➕ ساخت محصول جدید در «{_shorten(cat.name, 26)}»",
                    prompt="نام محصول (۱ تا ۲۰۰ نویسه) را در خط اول ارسال کنید:",
                    cancel_cb=f"{PICK_CAT_PREFIX}{cat.pk}",
                    error_notice="نام محصول معتبر نیست.",
                ),
                "",
            )
        prod_name = " ".join(lines[0].split())
        prod_desc = "\n".join(lines[1:])[:1500] if len(lines) > 1 else ""
        with transaction.atomic():
            if not cat.is_active:
                cat.is_active = True
                cat.save(update_fields=["is_active"])
            last_ord = Product.objects.filter(category=cat).aggregate(m=models.Max("sort_order"))["m"]
            prd = Product(
                category=cat,
                name=prod_name,
                slug=_unique_slug(Product, prod_name, "prod"),
                description=prod_desc,
                is_active=True,
                sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
            )
            prd.full_clean()
            prd.save()
        clear_pending_input(bot_id, chat_id)
        cache.set(draft_plan_key(bot_id, chat_id), {"product_id": prd.pk, "product_name": prd.name}, STATE_TTL)
        return _render_mode_picker(prd), ""

    if mode == "plan_spec":
        draft = cache.get(draft_plan_key(bot_id, chat_id))
        if not draft or not draft.get("product_id"):
            clear_all_state(bot_id, chat_id)
            return _render_category_picker(), ""
        prd = Product.objects.select_related("category").filter(pk=draft["product_id"]).first()
        if prd is None:
            clear_all_state(bot_id, chat_id)
            return _render_category_picker(), ""
        req_in = bool(draft.get("requires_input", False))
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if len(lines) < 3 and "|" in (raw_text or ""):
            lines = [p.strip() for p in raw_text.split("|") if p.strip()]
        title_p, prompt_p = _plan_spec_prompt_text(product_name=prd.name, requires_input=req_in)
        if len(lines) < 3:
            return (
                _render_prompt(
                    title=title_p,
                    prompt=prompt_p,
                    cancel_cb=f"{PICK_PROD_PREFIX}{prd.pk}",
                    error_notice="لطفاً حداقل ۳ خط (نام پلن، قیمت تومانی و مدت به روز) را ارسال کنید.",
                ),
                "",
            )
        plan_name = " ".join(lines[0].split())
        price_clean = "".join(lines[1].translate(_DIGIT_MAP).split())
        days_clean = "".join(lines[2].translate(_DIGIT_MAP).split())
        custom_prompt = " ".join(lines[3].split()) if (req_in and len(lines) >= 4) else ""

        if not price_clean.isdecimal() or not days_clean.isdecimal() or int(days_clean) < 1:
            return (
                _render_prompt(
                    title=title_p,
                    prompt=prompt_p,
                    cancel_cb=f"{PICK_PROD_PREFIX}{prd.pk}",
                    error_notice="قیمت باید عدد صحیح غیرمنفی و مدت اشتراک عدد صحیح حداقل ۱ روز باشد.",
                ),
                "",
            )

        try:
            with transaction.atomic():
                if not prd.category.is_active:
                    prd.category.is_active = True
                    prd.category.save(update_fields=["is_active"])
                if not prd.is_active:
                    prd.is_active = True
                    prd.save(update_fields=["is_active"])
                last_ord = ProductPlan.objects.filter(product=prd).aggregate(m=models.Max("sort_order"))["m"]
                plan = ProductPlan(
                    product=prd,
                    name=plan_name,
                    price=Decimal(int(price_clean)),
                    duration_days=int(days_clean),
                    manual_fulfillment=True,
                    requires_customer_input=req_in,
                    customer_input_prompt=custom_prompt,
                    is_active=True,
                    sort_order=(int(last_ord) + 1) if last_ord is not None else 1,
                )
                plan.full_clean()
                plan.save()
        except ValidationError as exc:
            return (
                _render_prompt(
                    title=title_p,
                    prompt=prompt_p,
                    cancel_cb=f"{PICK_PROD_PREFIX}{prd.pk}",
                    error_notice=" ".join(exc.messages),
                ),
                "",
            )

        clear_all_state(bot_id, chat_id)
        mode_desc = (
            f"با دریافت مشخصات اکانت («{plan.effective_customer_input_prompt}»)"
            if req_in
            else "تحویل دستی اپراتور بدون دریافت ورودی"
        )
        return (
            render_manual_admin_hub(
                notice=(
                    f"✅ پلن تحویل دستی «{prd.name} — {plan.name}» "
                    f"({_number(plan.price)} {TOMAN_UNIT} · {_number(plan.duration_days)} روز · {mode_desc}) "
                    f"با موفقیت ساخته و در ویترین ربات فعال شد!"
                )
            ),
            "",
        )

    clear_all_state(bot_id, chat_id)
    return render_manual_admin_hub(), ""
