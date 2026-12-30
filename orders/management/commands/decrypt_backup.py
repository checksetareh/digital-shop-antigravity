"""Decrypt an encrypted `.json.gz.enc` Telegram shop backup archive using the server's STOCK_MASTER_KEY."""

import gzip
import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from orders.backups import decrypt_backup_bytes


class Command(BaseCommand):
    help = "Decrypt a `.json.gz.enc` shop backup archive produced by send_telegram_backup."

    def add_arguments(self, parser):
        parser.add_argument("input_file", type=str, help="Path to the encrypted `.json.gz.enc` backup file.")
        parser.add_argument(
            "--output",
            type=str,
            default="",
            help="Destination path for decrypted `.json` or `.json.gz` file.",
        )

    def handle(self, *args, **options):
        src = Path(options["input_file"])
        if not src.is_file():
            raise CommandError(f"فایل ورودی یافت نشد: {src}")

        try:
            gzipped = decrypt_backup_bytes(src.read_bytes())
            plain_json = gzip.decompress(gzipped)
            parsed = json.loads(plain_json.decode("utf-8"))
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        except Exception as exc:
            raise CommandError(f"فایل بکاپ نامعتبر یا آسیب‌دیده است: {exc}") from None

        out_arg = (options["output"] or "").strip()
        if out_arg:
            dest = Path(out_arg)
        else:
            name = src.name[:-4] if src.name.endswith(".enc") else (src.name + ".decrypted.json.gz")
            dest = src.with_name(name)

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.name.endswith(".gz"):
            dest.write_bytes(gzipped)
        else:
            dest.write_bytes(plain_json)

        self.stdout.write(
            self.style.SUCCESS(
                f"Decrypted backup verified (records={parsed.get('total_records', 0)}) -> {dest}"
            )
        )
