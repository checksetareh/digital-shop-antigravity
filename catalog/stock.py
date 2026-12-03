"""Register encrypted delivery units and serialize their sale transitions."""

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from django.views.decorators.debug import sensitive_variables

from .models import ProductPlan, StockKeyIdentity, StockUnit
from .stock_crypto import seal_payload, stock_key_identity


_DUPLICATE = "یک واحد موجودی با همین محتوای تحویل قبلاً ثبت شده است."
_validate_link = URLValidator(schemes=["http", "https"])


@sensitive_variables("payload")
def _build_stock_unit(*, plan, kind, payload):
    if kind not in StockUnit.Kind.values:
        raise ValidationError("نوع تحویل معتبر نیست.")
    if not isinstance(payload, str) or not payload.strip():
        raise ValidationError("محتوای قابل تحویل را وارد کنید.")
    payload = payload.strip().replace("\r\n", "\n")
    if kind == StockUnit.Kind.LINK:
        try:
            _validate_link(payload)
        except ValidationError:
            raise ValidationError("نشانی لینک خصوصی معتبر نیست.") from None
    ciphertext, fingerprint = seal_payload(payload)
    return StockUnit(plan=plan, kind=kind, ciphertext=ciphertext, fingerprint=fingerprint)


@sensitive_variables("payload")
def prepare_stock_unit(*, plan, kind, payload):
    unit = _build_stock_unit(plan=plan, kind=kind, payload=payload)
    if StockUnit.objects.filter(fingerprint=unit.fingerprint).exists():
        raise ValidationError(_DUPLICATE)
    return unit


def _check_stock_key():
    digest = stock_key_identity()
    key, _ = StockKeyIdentity.objects.get_or_create(pk=1, defaults={"digest": digest})
    if key.digest != digest:
        raise ValidationError("کلید تنظیم‌شده با کلید موجودی این دیتابیس مطابقت ندارد.")


def persist_stock_unit(unit):
    try:
        with transaction.atomic():
            _check_stock_key()
            unit.save(force_insert=True)
    except IntegrityError as exc:
        if exc.__cause__.diag.constraint_name == "catalog_stock_fingerprint_unique":
            raise ValidationError(_DUPLICATE) from None
        raise
    return unit


@sensitive_variables("payload")
def create_stock_unit(*, plan, kind, payload):
    return persist_stock_unit(prepare_stock_unit(plan=plan, kind=kind, payload=payload))


def _existing_rows(numbered_units):
    existing = set(StockUnit.objects.filter(fingerprint__in=[unit.fingerprint for _, unit in numbered_units])
                   .values_list("fingerprint", flat=True))
    return [f"ردیف {i} · {_DUPLICATE}" for i, unit in numbered_units if unit.fingerprint in existing]


@sensitive_variables()
def preview_stock_codes(plan, payload):
    lines = payload.splitlines()
    if not 1 <= len(lines) <= 200:
        raise ValidationError("در هر نوبت ۱ تا ۲۰۰ ردیف کد وارد کنید.")
    numbered, errors, seen = [], [], set()
    for i, line in enumerate(lines, 1):
        if not line.strip():
            errors.append(f"ردیف {i} · کد خالی است.")
            continue
        unit = _build_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=line)
        if unit.fingerprint in seen:
            errors.append(f"ردیف {i} · کد در همین فهرست تکرار شده است.")
        seen.add(unit.fingerprint)
        numbered.append((i, unit))
    errors.extend(_existing_rows(numbered))
    if errors:
        raise ValidationError(errors)
    return [unit for _, unit in numbered]


def insert_stock_codes(units):
    try:
        with transaction.atomic():
            _check_stock_key()
            return StockUnit.objects.bulk_create(units)
    except IntegrityError as exc:
        if exc.__cause__.diag.constraint_name == "catalog_stock_fingerprint_unique":
            raise ValidationError(_existing_rows(list(enumerate(units, 1))) or [_DUPLICATE]) from None
        raise


def archive_units(queryset):
    return queryset.filter(status=StockUnit.Status.AVAILABLE).update(status=StockUnit.Status.ARCHIVED)


def restore_units(queryset):
    return queryset.filter(status=StockUnit.Status.ARCHIVED).update(status=StockUnit.Status.AVAILABLE)
