import asyncio
from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import (
    TelegramNetworkError, TelegramNotFound, TelegramRetryAfter, TelegramUnauthorizedError,
)
from aiogram.utils.token import TokenValidationError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config.operations import logger
from telegram_bot.alert_worker import flush_admin_alerts
from telegram_bot.bot_commands import sync_telegram_bot_commands
from telegram_bot.broadcast_worker import flush_broadcast_batch, flush_customer_notifications
from telegram_bot.handlers import create_dispatcher
from telegram_bot.supplier_worker import flush_supplier_jobs
from telegram_bot.support_worker import flush_support_notifications
from telegram_bot.transport import make_session


class Command(BaseCommand):
    help = "Run the Telegram catalog bot using long polling."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check", action="store_true",
            help="Verify the bot identity and webhook status, then exit without polling.",
        )

    def handle(self, *args, **options):
        if getattr(settings, "TELEGRAM_WEBHOOK_ENABLED", False) and not options["check"]:
            raise CommandError(
                "متغیر TELEGRAM_WEBHOOK_ENABLED=True فعال است. در حالت Webhook نباید هم‌زمان runbot (Long Polling) اجرا شود."
            )
        token = settings.TELEGRAM_BOT_TOKEN.strip()
        if not token:
            raise CommandError("برای اجرای ربات، TELEGRAM_BOT_TOKEN را تنظیم کنید.")
        try:
            asyncio.run(self.poll(token, check_only=options["check"]))
        except (TokenValidationError, TelegramUnauthorizedError, TelegramNotFound):
            raise CommandError("توکن ربات نامعتبر است. TELEGRAM_BOT_TOKEN را بررسی کنید.") from None
        except TelegramRetryAfter as exc:
            raise CommandError(
                f"تلگرام تعداد درخواست‌ها را محدود کرده است. {exc.retry_after} ثانیه صبر کنید و دوباره اجرا کنید."
            ) from None
        except (asyncio.TimeoutError, TelegramNetworkError):
            if settings.TELEGRAM_PROXY_URL:
                raise CommandError(
                    "پاسخ تلگرام از طریق پروکسی دریافت نشد. اتصال برنامهٔ پروکسی، نوع و پورت آن را بررسی کنید."
                ) from None
            raise CommandError(
                "پاسخ API تلگرام دریافت نشد. اتصال Python در همین ویندوز "
                "به api.telegram.org روی پورت ۴۴۳ را بررسی کنید."
            ) from None
        except KeyboardInterrupt:
            pass
        except CommandError:
            raise
        except Exception:
            logger.error("event=bot.runtime outcome=error")
            raise CommandError("اجرای ربات با خطای غیرمنتظره متوقف شد.") from None

    async def startup_request(self, request, *, check_only):
        while True:
            try:
                return await request()
            except TelegramRetryAfter as exc:
                if check_only:
                    raise
                self.stdout.write(
                    f"تلگرام تعداد درخواست‌ها را محدود کرده است. ربات پس از {exc.retry_after} ثانیه دوباره تلاش می‌کند."
                )
                self.stdout.flush()
                await asyncio.sleep(exc.retry_after)

    async def poll(self, token, *, check_only):
        session = make_session(settings.TELEGRAM_PROXY_URL)
        async with Bot(token, session=session) as bot:
            route = "از طریق پروکسی" if session.proxy else "مستقیم"
            self.stdout.write(f"در حال اتصال به api.telegram.org ({route}) و بررسی توکن ربات…")
            self.stdout.flush()
            identity = await self.startup_request(bot.me, check_only=check_only)
            if settings.ZIBAL_SANDBOX_ENABLED and (identity.username or "").lower() != settings.ZIBAL_SANDBOX_BOT_USERNAME.lower():
                raise CommandError("نام ربات آزمایشی با ZIBAL_SANDBOX_BOT_USERNAME مطابقت ندارد.")
            self.stdout.write(f"تلگرام هویت ربات @{identity.username} را تأیید کرد.")
            webhook = await self.startup_request(bot.get_webhook_info, check_only=check_only)
            if webhook.url:
                raise CommandError("این ربات webhook فعال دارد. برای polling از ربات آزمایشی بدون webhook استفاده کنید.")
            if check_only:
                self.stdout.write("بررسی اتصال موفق بود. webhook غیرفعال است.")
                return
            with suppress(Exception):
                await sync_telegram_bot_commands(bot)
            self.stdout.write(f"دریافت پیام‌ها شروع می‌شود. در گفت‌وگوی خصوصی @{identity.username} فرمان /start را بفرستید.")
            self.stdout.flush()

            async def _support_outbox_pump():
                while True:
                    await asyncio.sleep(3)
                    with suppress(Exception):
                        await flush_supplier_jobs(bot, max_jobs=5)
                    with suppress(Exception):
                        await flush_support_notifications(bot)
                    with suppress(Exception):
                        await flush_admin_alerts(bot)
                    with suppress(Exception):
                        await flush_customer_notifications(bot)
                    with suppress(Exception):
                        await flush_broadcast_batch(bot, max_batch=25, spacing_seconds=0.05)

            pump_task = asyncio.create_task(_support_outbox_pump())
            try:
                await create_dispatcher().start_polling(bot, close_bot_session=False)
            finally:
                pump_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pump_task
