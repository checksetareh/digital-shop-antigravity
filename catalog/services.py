"""Shared catalog lifecycle rules."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from .models import (
    CatalogQuerySet,
    CategoryQuerySet,
    DEFAULT_SUPPORT_FAQ_MAX_ITEMS,
    DiscountCodeQuerySet,
    MAX_SUPPORT_FAQ_ITEMS_LIMIT,
    Product,
    ProductPlanQuerySet,
    ProductQuerySet,
    RequiredJoinTarget,
    StorefrontSettings,
    SupportFaqItem,
    _DISCOUNT_CODE_DIGITS,
)
from .validators import (
    is_valid_telegram_chat_reference,
    is_valid_telegram_join_url,
    normalize_telegram_chat_reference,
    normalize_telegram_join_url,
)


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
    cat_ids = list(categories.values_list("pk", flat=True))
    restored = categories.restore()
    if restored and cat_ids:
        from .models import ProductPlan
        from orders.waitlist import dispatch_back_in_stock_alerts_for_plans

        plan_ids = list(ProductPlan.objects.sellable().filter(product__category_id__in=cat_ids).values_list("pk", flat=True))
        if plan_ids:
            dispatch_back_in_stock_alerts_for_plans(plan_ids)
    return restored


def archive_products(products: ProductQuerySet) -> int:
    """Archive only the selected products, preserving each plan's state."""
    return products.archive()


def restore_products(products: ProductQuerySet) -> int:
    prod_ids = list(products.values_list("pk", flat=True))
    restored = products.restore()
    if restored and prod_ids:
        from .models import ProductPlan
        from orders.waitlist import dispatch_back_in_stock_alerts_for_plans

        plan_ids = list(ProductPlan.objects.sellable().filter(product_id__in=prod_ids).values_list("pk", flat=True))
        if plan_ids:
            dispatch_back_in_stock_alerts_for_plans(plan_ids)
    return restored


def archive_plans(plans: ProductPlanQuerySet) -> int:
    return plans.archive()


def restore_plans(plans: ProductPlanQuerySet) -> int:
    plan_ids = list(plans.values_list("pk", flat=True))
    restored = plans.restore()
    if restored and plan_ids:
        from orders.waitlist import dispatch_back_in_stock_alerts_for_plans

        dispatch_back_in_stock_alerts_for_plans(plan_ids)
    return restored


def archive_buttons(buttons: CatalogQuerySet) -> int:
    return buttons.archive()


def restore_buttons(buttons: CatalogQuerySet) -> int:
    return buttons.restore()


def archive_discount_codes(codes: DiscountCodeQuerySet) -> int:
    return codes.archive()


def restore_discount_codes(codes: DiscountCodeQuerySet) -> int:
    return codes.restore()


def archive_join_targets(targets: CatalogQuerySet) -> int:
    return targets.archive()


def restore_join_targets(targets: CatalogQuerySet) -> int:
    return targets.restore()


def archive_supplier_providers(providers: CatalogQuerySet) -> int:
    return providers.archive()


def restore_supplier_providers(providers: CatalogQuerySet) -> int:
    return providers.restore()


def archive_support_faqs(faqs: CatalogQuerySet) -> int:
    return faqs.archive()


def restore_support_faqs(faqs: CatalogQuerySet) -> int:
    return faqs.restore()


def update_support_faq_settings(
    *,
    intro_text: str | None = None,
    max_items: int | None = None,
) -> StorefrontSettings:
    with transaction.atomic():
        obj = _get_or_create_storefront_singleton_for_update()
        update_fields = ["updated_at"]
        if intro_text is not None:
            cleaned = (intro_text or "").strip()
            reset_tokens = {"-", "0", "پیش‌فرض", "پیشفرض", "default", "reset"}
            new_intro = "" if cleaned.lower() in reset_tokens else cleaned
            if len(new_intro) > 800:
                raise ValidationError("متن راهنمای بالای صفحهٔ سؤالات پرتکرار حداکثر می‌تواند ۸۰۰ نویسه باشد.")
            obj.support_faq_intro_text = new_intro
            update_fields.append("support_faq_intro_text")
        if max_items is not None:
            raw_num = str(max_items).translate(_DISCOUNT_CODE_DIGITS).strip()
            if not raw_num.isascii() or not raw_num.isdecimal():
                raise ValidationError(
                    f"تعداد سؤالات نمایشی باید عددی صحیح بین ۱ تا {MAX_SUPPORT_FAQ_ITEMS_LIMIT} باشد."
                )
            val = int(raw_num)
            if not 1 <= val <= MAX_SUPPORT_FAQ_ITEMS_LIMIT:
                raise ValidationError(
                    f"حداکثر تعداد سؤالات پرتکرار نمایشی باید بین ۱ تا {MAX_SUPPORT_FAQ_ITEMS_LIMIT} مورد باشد."
                )
            obj.support_faq_max_items = val
            update_fields.append("support_faq_max_items")
        obj.save(update_fields=update_fields)
        return obj


def _parse_faq_question_and_answer(raw_text: str) -> tuple[str, str]:
    normalized = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValidationError("عنوان سؤال و متن پاسخ را وارد کنید.")
    lines = normalized.split("\n")
    first_line = lines[0].strip()
    if "|" in first_line and len(lines) == 1:
        q_part, a_part = first_line.split("|", 1)
        return q_part.strip(), a_part.strip()
    if len(lines) >= 2:
        q_part = first_line
        a_part = "\n".join(lines[1:]).strip()
        if q_part and a_part:
            return q_part, a_part
    if "|" in normalized:
        q_part, a_part = normalized.split("|", 1)
        return q_part.strip(), a_part.strip()
    raise ValidationError(
        "ساختار ورودی نامعتبر است. خط اول را «عنوان سؤال» و خط‌های بعدی را «متن کامل پاسخ» بنویسید (یا از قالب «سؤال | پاسخ» استفاده کنید)."
    )


def create_support_faq_from_input(
    raw_text: str,
    *,
    scope: str = SupportFaqItem.Scope.ALL,
    product_id: int | None = None,
) -> SupportFaqItem:
    question, answer = _parse_faq_question_and_answer(raw_text)
    if scope not in SupportFaqItem.Scope.values:
        scope = SupportFaqItem.Scope.ALL
    product = None
    if product_id is not None:
        product = Product.objects.filter(pk=product_id).first()
        if product is None:
            raise ValidationError("محصول انتخاب‌شده یافت نشد.")
    with transaction.atomic():
        last_order = SupportFaqItem.objects.aggregate(m=models.Max("sort_order"))["m"]
        next_sort = (int(last_order) + 1) if last_order is not None else 1
        item = SupportFaqItem(
            question=question,
            answer=answer,
            scope=scope,
            product=product,
            is_active=True,
            sort_order=next_sort,
        )
        item.full_clean()
        item.save()
        return item


def update_support_faq_question(faq_id: int, raw_question: str) -> SupportFaqItem:
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار یافت نشد.")
        item.question = " ".join((raw_question or "").split())
        item.full_clean()
        item.save(update_fields=["question", "updated_at"])
        return item


def update_support_faq_answer(faq_id: int, raw_answer: str) -> SupportFaqItem:
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار یافت نشد.")
        item.answer = (raw_answer or "").strip()
        item.full_clean()
        item.save(update_fields=["answer", "updated_at"])
        return item


def cycle_support_faq_scope(faq_id: int) -> SupportFaqItem:
    order = (
        SupportFaqItem.Scope.ALL,
        SupportFaqItem.Scope.GENERAL,
        SupportFaqItem.Scope.WARRANTY,
    )
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار یافت نشد.")
        idx = order.index(item.scope) if item.scope in order else 0
        item.scope = order[(idx + 1) % len(order)]
        item.save(update_fields=["scope", "updated_at"])
        return item


def update_support_faq_sort_order(faq_id: int, raw_sort_order: str | int) -> SupportFaqItem:
    cleaned = str(raw_sort_order).translate(_DISCOUNT_CODE_DIGITS).strip()
    if not cleaned.isascii() or not cleaned.isdecimal():
        raise ValidationError("ترتیب نمایش باید یک عدد صحیح غیرمنفی (مثلاً 1 یا 2) باشد.")
    val = int(cleaned)
    if val > 10000:
        raise ValidationError("ترتیب نمایش نباید بیش از ۱۰٬۰۰۰ باشد.")
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار یافت نشد.")
        item.sort_order = val
        item.save(update_fields=["sort_order", "updated_at"])
        return item


def toggle_single_support_faq(faq_id: int) -> SupportFaqItem:
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار یافت نشد.")
        item.is_active = not item.is_active
        item.updated_at = timezone.now()
        item.save(update_fields=["is_active", "updated_at"])
        return item


def delete_archived_support_faq(faq_id: int) -> str:
    with transaction.atomic():
        item = SupportFaqItem.objects.select_for_update().filter(pk=faq_id).first()
        if item is None:
            raise ValidationError("این سؤال پرتکرار قبلاً حذف شده است.")
        reason = deletion_block_reason(item)
        if reason:
            raise ValidationError(reason)
        label = item.question
        item.delete()
        return label


def _get_or_create_storefront_singleton_for_update() -> StorefrontSettings:
    obj = StorefrontSettings.objects.select_for_update().filter(pk=1).first()
    if obj is None:
        try:
            with transaction.atomic():
                obj = StorefrontSettings.objects.create(
                    pk=1,
                    store_credit_enabled=settings.STORE_CREDIT_ENABLED,
                    support_tickets_enabled=settings.SUPPORT_TICKETS_ENABLED,
                    forced_join_enabled=settings.FORCED_JOIN_ENABLED,
                )
        except IntegrityError:
            pass
        obj = StorefrontSettings.objects.select_for_update().get(pk=1)
    return obj


def toggle_forced_join_flag() -> StorefrontSettings:
    with transaction.atomic():
        obj = _get_or_create_storefront_singleton_for_update()
        obj.forced_join_enabled = not obj.forced_join_enabled
        obj.save(update_fields=["forced_join_enabled", "updated_at"])
        return obj


def set_forced_join_message(raw_text: str) -> StorefrontSettings:
    cleaned = (raw_text or "").strip()
    reset_tokens = {"-", "پیش‌فرض", "پیشفرض", "default", "reset"}
    new_message = "" if cleaned.lower() in reset_tokens else cleaned
    if len(new_message) > 1000:
        raise ValidationError("متن پیام عضویت اجباری حداکثر می‌تواند ۱٬۰۰۰ نویسه باشد.")
    with transaction.atomic():
        obj = _get_or_create_storefront_singleton_for_update()
        obj.forced_join_message = new_message
        obj.full_clean()
        obj.save(update_fields=["forced_join_message", "updated_at"])
        return obj


def toggle_single_join_target(target_id: int) -> RequiredJoinTarget:
    with transaction.atomic():
        obj = RequiredJoinTarget.objects.select_for_update().filter(pk=target_id).first()
        if obj is None:
            raise ValidationError("این کانال یا گروه دیگر وجود ندارد.")
        obj.is_active = not obj.is_active
        obj.updated_at = timezone.now()
        obj.save(update_fields=["is_active", "updated_at"])
        return obj


def delete_archived_join_target(target_id: int) -> str:
    with transaction.atomic():
        obj = RequiredJoinTarget.objects.select_for_update().filter(pk=target_id).first()
        if obj is None:
            raise ValidationError("این کانال یا گروه قبلاً حذف شده است.")
        reason = deletion_block_reason(obj)
        if reason:
            raise ValidationError(reason)
        label = obj.title
        obj.delete()
        return label


def create_join_target_from_input(raw_text: str, *, kind: str) -> RequiredJoinTarget:
    if kind not in (RequiredJoinTarget.Kind.CHANNEL, RequiredJoinTarget.Kind.GROUP):
        raise ValidationError("نوع مقصد نامعتبر است.")
    lines = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
    if not lines:
        raise ValidationError("اطلاعات کانال یا گروه را وارد کنید.")

    default_noun = "کانال" if kind == RequiredJoinTarget.Kind.CHANNEL else "گروه"
    title = ""
    chat_reference = ""
    join_url = ""

    if len(lines) == 1:
        line0 = lines[0]
        norm_ref = normalize_telegram_chat_reference(line0)
        norm_url = normalize_telegram_join_url(line0)
        if is_valid_telegram_chat_reference(norm_ref) and norm_ref.startswith("@"):
            title = f"{default_noun} {norm_ref}"
            chat_reference = norm_ref
        elif is_valid_telegram_join_url(norm_url):
            title = f"{default_noun} رسمی فروشگاه"
            join_url = norm_url
        else:
            title = f"{default_noun} رسمی فروشگاه"
            chat_reference = line0
    elif len(lines) == 2:
        l0_ref = normalize_telegram_chat_reference(lines[0])
        l0_url = normalize_telegram_join_url(lines[0])
        l1_ref = normalize_telegram_chat_reference(lines[1])
        l1_url = normalize_telegram_join_url(lines[1])
        if is_valid_telegram_chat_reference(l0_ref) and is_valid_telegram_join_url(l1_url):
            title = f"{default_noun} رسمی فروشگاه"
            chat_reference = lines[0]
            join_url = lines[1]
        elif is_valid_telegram_join_url(l0_url) and is_valid_telegram_chat_reference(l1_ref):
            title = f"{default_noun} رسمی فروشگاه"
            chat_reference = lines[1]
            join_url = lines[0]
        else:
            title = lines[0]
            if is_valid_telegram_join_url(l1_url) and not is_valid_telegram_chat_reference(l1_ref):
                join_url = lines[1]
            else:
                chat_reference = lines[1]
    else:
        title = lines[0]
        l1_ref = normalize_telegram_chat_reference(lines[1])
        l1_url = normalize_telegram_join_url(lines[1])
        l2_ref = normalize_telegram_chat_reference(lines[2])
        if is_valid_telegram_join_url(l1_url) and not is_valid_telegram_chat_reference(l1_ref) and is_valid_telegram_chat_reference(l2_ref):
            join_url = lines[1]
            chat_reference = lines[2]
        else:
            chat_reference = lines[1]
            join_url = lines[2]

    with transaction.atomic():
        last_order = RequiredJoinTarget.objects.aggregate(m=models.Max("sort_order"))["m"]
        next_sort_order = (int(last_order) + 1) if last_order is not None else 1
        target = RequiredJoinTarget(
            title=title,
            kind=kind,
            chat_reference=chat_reference,
            join_url=join_url,
            is_active=True,
            sort_order=next_sort_order,
        )
        target.full_clean()
        target.save()
        return target
