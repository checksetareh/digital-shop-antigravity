"""Management command to generate and send an encrypted database backup & health summary to Admin Telegram."""

import asyncio
from pathlib import Path

from aiogram import Bot
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from orders.backups import (
    build_backup_archive_bundle,
    resolve_backup_target_chat_id,
    send_backup_to_telegram_async,
)
from telegram_bot.transport import make_session


class Command(BaseCommand):
    help = "Generate a compressed (and optionally Fernet-encrypted) DB backup and send it to Admin Telegram or disk."

    def add_arguments(self, parser):
        parser.add_argument(
            "--chat-id",
            type=int,
            default=None,
            help="Explicit Telegram chat ID override for receiving the backup file.",
        )
        parser.add_argument(
            "--output",
            type=str,
            default="",
            help="Optional local file path to write the backup archive without sending via Telegram.",
        )
        parser.add_argument(
            "--plain-gzip",
            action="store_true",
            help="Write plain .json.gz without outer Fernet archive encryption (stock ciphertexts remain encrypted).",
        )

    def handle(self, *args, **options):
        output_path = (options["output"] or "").strip()
        plain_gzip = bool(options["plain_gzip"])

        if output_path:
            bundle = build_backup_archive_bundle(encrypt=(False if plain_gzip else None))
            dest = Path(output_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(bundle.payload_bytes)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Backup written to {dest} ({len(bundle.payload_bytes)} bytes, records={bundle.records_count}, encrypted={bundle.is_encrypted})"
                )
            )
            return

        token = settings.TELEGRAM_BOT_TOKEN.strip()
        if not token:
            raise CommandError("برای ارسال بکاپ به تلگرام، TELEGRAM_BOT_TOKEN باید در .env تنظیم شده باشد.")
        target_chat = options["chat_id"] or resolve_backup_target_chat_id()
        if not target_chat:
            raise CommandError("شناسهٔ تلگرام مقصد بکاپ یافت نشد (--chat-id یا BOT_ADMIN_IDS را تنظیم کنید).")

        async def _send():
            async with Bot(token, session=make_session(settings.TELEGRAM_PROXY_URL)) as bot:
                return await send_backup_to_telegram_async(
                    bot,
                    target_chat_id=target_chat,
                    mark_scheduled=True,
                )

        try:
            bundle = asyncio.run(_send())
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None

        self.stdout.write(
            self.style.SUCCESS(
                f"Backup '{bundle.filename}' sent to chat {target_chat} ({bundle.records_count} records, sha256={bundle.sha256_hex[:16]})."
            )
        )
