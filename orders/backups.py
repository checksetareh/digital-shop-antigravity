"""Encrypted database snapshot & operational health report delivery to Admin Telegram."""

import asyncio
import base64
from dataclasses import dataclass
from datetime import timedelta
import gzip
import hashlib
import json
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import BufferedInputFile
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.utils import timezone

from catalog.models import ProductPlan, StockUnit
from catalog.selectors import low_stock_plans
from .alerts import AlertRuntimeConfig, get_alert_runtime_config, mark_auto_backup_completed
from .card_to_card import pending_c2c_submissions_queryset
from .delivery import delayed_deliveries
from .manual_fulfillment import waiting_manual_orders
from .models import Customer, Order, SupportTicket
from .reporting import format_persian_amount
from .selectors import financial_review_order_ids
from .suppliers import failed_or_fallback_supplier_orders
from .vip import active_banned_customers_q


TEHRAN_TZ = ZoneInfo("Asia/Tehran")
BACKUP_MAGIC_HEADER = b"AGYBAK1\n"
BACKUP_APP_LABELS = ("catalog", "orders")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


@dataclass(frozen=True, slots=True)
class BackupArchiveBundle:
    filename: str
    payload_bytes: bytes
    sha256_hex: str
    is_encrypted: bool
    records_count: int
    caption_text: str


def _derive_backup_fernet() -> Fernet:
    """Derive a domain-separated Fernet key from STOCK_MASTER_KEY (or SECRET_KEY fallback in tests)."""
    seed_material = (getattr(settings, "STOCK_MASTER_KEY", "") or "").strip()
    if not seed_material:
        seed_material = settings.SECRET_KEY
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"agy-shop-telegram-backup-salt-v1",
        info=b"agy-shop-database-backup-archive-v1",
    )
    derived = hkdf.derive(seed_material.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_backup_bytes(gzipped_bytes: bytes) -> bytes:
    token = _derive_backup_fernet().encrypt(gzipped_bytes)
    return BACKUP_MAGIC_HEADER + token


def decrypt_backup_bytes(encrypted_bytes: bytes) -> bytes:
    raw = encrypted_bytes
    if raw.startswith(BACKUP_MAGIC_HEADER):
        raw = raw[len(BACKUP_MAGIC_HEADER):]
    try:
        return _derive_backup_fernet().decrypt(raw)
    except InvalidToken as exc:
        raise ValidationError(
            "رمزگشایی فایل بکاپ ممکن نشد. مطمئن شوید STOCK_MASTER_KEY همان کلید سرور مبدأ است."
        ) from exc


def resolve_backup_target_chat_id(cfg: AlertRuntimeConfig | None = None) -> int | None:
    cfg = get_alert_runtime_config() if cfg is None else cfg
    if cfg.backup_target_chat_id and cfg.backup_target_chat_id != 0:
        return int(cfg.backup_target_chat_id)
    for aid in settings.BOT_ADMIN_IDS:
        if isinstance(aid, int) and aid > 0:
            return aid
    first_db_admin = (
        Customer.objects.filter(is_bot_admin=True, telegram_id__gt=0)
        .exclude(active_banned_customers_q())
        .order_by("pk")
        .values_list("telegram_id", flat=True)
        .first()
    )
    if first_db_admin:
        return int(first_db_admin)
    if cfg.target_chat_id and cfg.target_chat_id != 0:
        return int(cfg.target_chat_id)
    return None


def build_shop_health_summary_text(*, cfg: AlertRuntimeConfig | None = None) -> str:
    """Build a concise operational health & queue status report in Persian."""
    cfg = get_alert_runtime_config() if cfg is None else cfg
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")

    now_fa = timezone.now().astimezone(TEHRAN_TZ).strftime("%Y/%m/%d ساعت %H:%M").translate(_PERSIAN_DIGITS)
    customers_cnt = Customer.objects.count()
    confirmed_orders_cnt = Order.objects.filter(status=Order.Status.CONFIRMED).count()
    avail_stock_cnt = StockUnit.objects.filter(status=StockUnit.Status.AVAILABLE).count()
    reserved_stock_cnt = StockUnit.objects.filter(status=StockUnit.Status.RESERVED).count()
    delayed_cnt = delayed_deliveries().count()
    review_cnt = len(financial_review_order_ids())
    waiting_manual_cnt = waiting_manual_orders().count()
    supplier_fail_cnt = failed_or_fallback_supplier_orders().count()
    open_tickets_cnt = SupportTicket.objects.filter(status=SupportTicket.Status.OPEN).count()
    pending_c2c_cnt = pending_c2c_submissions_queryset().count()
    low_stock_cnt = low_stock_plans(threshold=cfg.low_stock_threshold).count()
    sellable_plans_cnt = ProductPlan.objects.sellable().count()

    issues = delayed_cnt + review_cnt + supplier_fail_cnt
    badge = "🟢 سالم و پایدار" if issues == 0 else f"🟡 نیازمند توجه ({format_persian_amount(issues)} مورد عملیاتی)"

    lines = [
        f"🩺 وضعیت سلامت فروشگاه · {badge}",
        f"🕒 زمان گزارش · {now_fa}",
        f"👥 مشتریان: {format_persian_amount(customers_cnt)} · سفارش‌های موفق: {format_persian_amount(confirmed_orders_cnt)}",
        f"📦 پلن‌های فعال: {format_persian_amount(sellable_plans_cnt)} · موجودی آزاد انبار: {format_persian_amount(avail_stock_cnt)} (رزرو: {format_persian_amount(reserved_stock_cnt)})",
    ]
    if low_stock_cnt:
        lines.append(f"⚠️ پلن‌های دارای موجودی اندک: {format_persian_amount(low_stock_cnt)} پلن")
    if pending_c2c_cnt:
        lines.append(f"💳 رسیدهای کارت‌به‌کارت منتظر تأیید: {format_persian_amount(pending_c2c_cnt)}")
    if waiting_manual_cnt:
        lines.append(f"👨‍💻 سفارش‌های تحویل دستی منتظر اپراتور: {format_persian_amount(waiting_manual_cnt)}")
    if open_tickets_cnt:
        lines.append(f"🎫 تیکت‌های پشتیبانی باز: {format_persian_amount(open_tickets_cnt)}")
    if delayed_cnt or review_cnt or supplier_fail_cnt:
        lines.append(
            f"🚨 صف بررسی · تحویل معوق: {format_persian_amount(delayed_cnt)} · بررسی مالی: {format_persian_amount(review_cnt)} · خطای API: {format_persian_amount(supplier_fail_cnt)}"
        )
    return "\n".join(lines)


def build_backup_archive_bundle(
    *,
    encrypt: bool | None = None,
    include_health: bool | None = None,
) -> BackupArchiveBundle:
    """
    Create a compressed (and by default Fernet-encrypted) full logical JSON snapshot of `catalog` and `orders`.
    Note: `.env` secrets and `STOCK_MASTER_KEY` are NEVER included in the archive, and `StockUnit.ciphertext`
    remains double-encrypted (inner Fernet stock cipher + outer HKDF backup Fernet envelope).
    """
    cfg = get_alert_runtime_config()
    do_encrypt = cfg.backup_encrypt_archive if encrypt is None else bool(encrypt)
    do_health = cfg.auto_health_report_enabled if include_health is None else bool(include_health)

    now = timezone.now()
    stamp = now.astimezone(TEHRAN_TZ).strftime("%Y%m%d-%H%M%S")

    serialized_objects: list[dict] = []
    model_counts: dict[str, int] = {}
    for app_label in BACKUP_APP_LABELS:
        app_cfg = apps.get_app_config(app_label)
        for model in app_cfg.get_models():
            if not model._meta.managed or model._meta.proxy:
                continue
            qs = model._default_manager.all().order_by("pk")
            raw_json = serializers.serialize("json", qs)
            items = json.loads(raw_json)
            model_key = f"{app_label}.{model._meta.model_name}"
            model_counts[model_key] = len(items)
            serialized_objects.extend(items)

    envelope = {
        "format": "agy-digital-shop-backup-v1",
        "created_at": now.isoformat(),
        "environment": settings.SHOP_ENVIRONMENT,
        "apps": list(BACKUP_APP_LABELS),
        "total_records": len(serialized_objects),
        "model_counts": model_counts,
        "objects": serialized_objects,
    }
    plain_json_bytes = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gzipped_bytes = gzip.compress(plain_json_bytes, compresslevel=6)

    if do_encrypt:
        final_bytes = encrypt_backup_bytes(gzipped_bytes)
        filename = f"shop-backup-{stamp}.json.gz.enc"
        enc_label = "🔒 رمزنگاری‌شده با کلید سرور (Fernet-HKDF)"
    else:
        final_bytes = gzipped_bytes
        filename = f"shop-backup-{stamp}.json.gz"
        enc_label = "📦 فشرده (GZip — موجودی‌ها همچنان با کلید انبار رمزنگاری هستند)"

    sha_short = hashlib.sha256(final_bytes).hexdigest()[:16]
    size_kb = max(1, (len(final_bytes) + 1023) // 1024)

    caption_parts = [
        "💾 فایل پشتیبان دیتابیس فروشگاه",
        f"• امنیت فایل · {enc_label}",
        f"• تعداد کل رکوردها · {format_persian_amount(len(serialized_objects))} رکورد",
        f"• حجم فایل · {format_persian_amount(size_kb)} کیلوبایت (SHA256: {sha_short})",
    ]
    if do_health:
        caption_parts.extend(["", build_shop_health_summary_text(cfg=cfg)])

    caption = "\n".join(caption_parts)
    if len(caption) > 1020:
        caption = caption[:1017] + "..."

    return BackupArchiveBundle(
        filename=filename,
        payload_bytes=final_bytes,
        sha256_hex=hashlib.sha256(final_bytes).hexdigest(),
        is_encrypted=do_encrypt,
        records_count=len(serialized_objects),
        caption_text=caption,
    )


def _prepare_due_scheduled_backup_sync(*, force: bool = False) -> tuple[int, BackupArchiveBundle] | None:
    try:
        cfg = get_alert_runtime_config()
        if not force:
            if not cfg.auto_backup_enabled:
                return None
            now = timezone.now()
            if cfg.last_auto_backup_at is not None:
                due_at = cfg.last_auto_backup_at + timedelta(hours=max(1, int(cfg.auto_backup_interval_hours)))
                if now < due_at:
                    return None
        target_chat = resolve_backup_target_chat_id(cfg)
        if not target_chat:
            return None
        bundle = build_backup_archive_bundle()
        return target_chat, bundle
    finally:
        connections.close_all()


def _mark_backup_sent_sync() -> None:
    try:
        mark_auto_backup_completed()
    finally:
        connections.close_all()


async def send_backup_to_telegram_async(
    bot: Bot,
    *,
    target_chat_id: int | None = None,
    mark_scheduled: bool = False,
) -> BackupArchiveBundle:
    """Build and upload the backup archive document to the target Telegram chat."""

    def _build_sync():
        try:
            chat = target_chat_id if target_chat_id is not None else resolve_backup_target_chat_id()
            if not chat:
                raise ValidationError(
                    "مقصد ارسال بکاپ مشخص نیست. شناسهٔ ادمین (BOT_ADMIN_IDS) یا چت مقصد بکاپ را تنظیم کنید."
                )
            return chat, build_backup_archive_bundle()
        finally:
            connections.close_all()

    resolved_chat, bundle = await asyncio.to_thread(_build_sync)
    doc = BufferedInputFile(bundle.payload_bytes, filename=bundle.filename)
    await bot.send_document(
        chat_id=resolved_chat,
        document=doc,
        caption=bundle.caption_text,
        parse_mode=None,
    )
    if mark_scheduled:
        await asyncio.to_thread(_mark_backup_sent_sync)
    return bundle


async def run_scheduled_auto_backup_if_due(bot: Bot) -> bool:
    """Check if an automated periodic backup is due and deliver it to the admin Telegram chat."""
    prepared = await asyncio.to_thread(_prepare_due_scheduled_backup_sync, force=False)
    if prepared is None:
        return False
    target_chat, bundle = prepared
    doc = BufferedInputFile(bundle.payload_bytes, filename=bundle.filename)
    await bot.send_document(
        chat_id=target_chat,
        document=doc,
        caption=bundle.caption_text,
        parse_mode=None,
    )
    await asyncio.to_thread(_mark_backup_sent_sync)
    return True
