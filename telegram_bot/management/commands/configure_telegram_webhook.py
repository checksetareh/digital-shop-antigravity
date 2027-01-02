"""Management command to inspect, register, or remove the Telegram Bot API HTTPS webhook."""

import asyncio
from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.utils.token import TokenValidationError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from telegram_bot.bot_commands import sync_telegram_bot_commands
from telegram_bot.handlers import create_dispatcher
from telegram_bot.transport import make_session
from telegram_bot.webhook_views import (
    resolve_public_telegram_webhook_url,
    resolve_telegram_webhook_secret,
)


class Command(BaseCommand):
    help = "Configure, inspect, or delete the optional Telegram Bot API HTTPS webhook."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument(
            "--info",
            action="store_true",
            help="Show current Telegram webhook status without modifying it.",
        )
        group.add_argument(
            "--set",
            dest="set_webhook",
            action="store_true",
            help="Register the HTTPS webhook URL and secret token with Telegram.",
        )
        group.add_argument(
            "--delete",
            dest="delete_webhook",
            action="store_true",
            help="Remove the active Telegram webhook so Long Polling (runbot) can be used.",
        )
        parser.add_argument(
            "--url",
            default="",
            help="Explicit full https:// webhook URL (overrides TELEGRAM_WEBHOOK_BASE_URL + TELEGRAM_WEBHOOK_PATH).",
        )
        parser.add_argument(
            "--drop-pending",
            action="store_true",
            help="Ask Telegram to drop queued pending updates when setting or deleting the webhook.",
        )

    def handle(self, *args, **options):
        token = (getattr(settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
        if not token:
            raise CommandError("برای مدیریت وب‌هوک ربات، ابتدا TELEGRAM_BOT_TOKEN را تنظیم کنید.")
        try:
            asyncio.run(self._execute(token, options))
        except (TokenValidationError, TelegramUnauthorizedError, TelegramNotFound):
            raise CommandError("توکن ربات نامعتبر است. TELEGRAM_BOT_TOKEN را بررسی کنید.") from None
        except TelegramRetryAfter as exc:
            raise CommandError(
                f"تلگرام موقتاً درخواست‌ها را محدود کرده است. {exc.retry_after} ثانیه صبر کنید و دوباره تلاش کنید."
            ) from None
        except (asyncio.TimeoutError, TelegramNetworkError):
            raise CommandError("ارتباط با سرور api.telegram.org برقرار نشد. شبکه یا تنظیمات پروکسی را بررسی کنید.") from None
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from None
        except TelegramAPIError as exc:
            raise CommandError(f"تلگرام درخواست وب‌هوک را نپذیرفت: {exc.message}") from None

    async def _execute(self, token: str, options: dict) -> None:
        session = make_session(getattr(settings, "TELEGRAM_PROXY_URL", ""))
        async with Bot(token, session=session) as bot:
            identity = await bot.me()
            if settings.ZIBAL_SANDBOX_ENABLED and (identity.username or "").lower() != settings.ZIBAL_SANDBOX_BOT_USERNAME.lower():
                raise CommandError("نام ربات آزمایشی با ZIBAL_SANDBOX_BOT_USERNAME مطابقت ندارد.")

            if options["info"]:
                info = await bot.get_webhook_info()
                local_mode = "Webhook فعال (TELEGRAM_WEBHOOK_ENABLED=True)" if settings.TELEGRAM_WEBHOOK_ENABLED else "Long Polling پیش‌فرض (TELEGRAM_WEBHOOK_ENABLED=False)"
                self.stdout.write(f"ربات تأییدشده: @{identity.username}")
                self.stdout.write(f"حالت تنظیم‌شده در سرور: {local_mode}")
                self.stdout.write(f"وضعیت وب‌هوک در تلگرام: {info.url or '(غیرفعال — آمادهٔ Long Polling)'}")
                self.stdout.write(f"آپدیت‌های در صف انتظار تلگرام: {info.pending_update_count}")
                if info.last_error_message:
                    self.stdout.write(f"آخرین خطای ثبت‌شده در تلگرام: {info.last_error_message}")
                return

            if options["delete_webhook"]:
                await bot.delete_webhook(drop_pending_updates=bool(options["drop_pending"]))
                self.stdout.write(
                    f"✅ وب‌هوک ربات @{identity.username} حذف شد. اکنون می‌توانید در حالت Long Polling دستور manage.py runbot را اجرا کنید."
                )
                return

            if options["set_webhook"]:
                webhook_url = resolve_public_telegram_webhook_url(options["url"])
                secret_token = resolve_telegram_webhook_secret()
                dispatcher = create_dispatcher()
                allowed_updates = dispatcher.resolve_used_update_types()
                try:
                    await bot.set_webhook(
                        url=webhook_url,
                        secret_token=secret_token,
                        allowed_updates=allowed_updates,
                        drop_pending_updates=bool(options["drop_pending"]),
                    )
                finally:
                    with suppress(Exception):
                        await dispatcher.workflow_data["menu_threads"].close()
                with suppress(Exception):
                    await sync_telegram_bot_commands(bot)
                self.stdout.write(f"✅ وب‌هوک امن ربات @{identity.username} با موفقیت روی {webhook_url} ثبت شد.")
                if not settings.TELEGRAM_WEBHOOK_ENABLED:
                    self.stdout.write(
                        "⚠️ یادآوری: در فایل محیط (.env) حتماً TELEGRAM_WEBHOOK_ENABLED=True را فعال و سرویس وب ASGI را ری‌استارت کنید."
                    )
