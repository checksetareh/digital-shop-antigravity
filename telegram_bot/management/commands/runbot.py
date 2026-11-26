import asyncio
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramNetworkError, TelegramNotFound, TelegramRetryAfter, TelegramUnauthorizedError,
)
from aiogram.utils.token import TokenValidationError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from telegram_bot.handlers import create_dispatcher


def make_session(proxy_url):
    if not proxy_url:
        return AiohttpSession()

    try:
        from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
    except ImportError:
        raise CommandError("برای استفاده از پروکسی، وابستگی‌های requirements.txt را در .venv نصب کنید.") from None

    try:
        proxy = urlsplit(proxy_url)
        if (proxy.scheme not in {"http", "socks5"} or not proxy.hostname or not proxy.port
                or proxy.path not in {"", "/"} or proxy.query or proxy.fragment):
            raise ValueError
        session = AiohttpSession(proxy=proxy_url)
    except ValueError:
        raise CommandError("در TELEGRAM_PROXY_URL نوع http یا socks5، آدرس و پورت پروکسی را وارد کنید.") from None

    # aiogram logs polling errors. Proxy responses can include connection details.
    @session.middleware()
    async def handle_proxy_errors(make_request, bot, method):
        try:
            return await make_request(bot, method)
        except (ProxyConnectionError, ProxyError, ProxyTimeoutError, TelegramNetworkError):
            raise TelegramNetworkError(method=method, message="پاسخ تلگرام از طریق پروکسی دریافت نشد.") from None

    return session


class Command(BaseCommand):
    help = "Run the Telegram catalog bot using long polling."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check", action="store_true",
            help="Verify the bot identity and webhook status, then exit without polling.",
        )

    def handle(self, *args, **options):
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
            self.stdout.write(f"تلگرام هویت ربات @{identity.username} را تأیید کرد.")
            webhook = await self.startup_request(bot.get_webhook_info, check_only=check_only)
            if webhook.url:
                raise CommandError("این ربات webhook فعال دارد. برای polling از ربات آزمایشی بدون webhook استفاده کنید.")
            if check_only:
                self.stdout.write("بررسی اتصال موفق بود. webhook غیرفعال است.")
                return
            self.stdout.write(f"دریافت پیام‌ها شروع می‌شود. در گفت‌وگوی خصوصی @{identity.username} فرمان /start را بفرستید.")
            self.stdout.flush()
            await create_dispatcher().start_polling(bot, close_bot_session=False)
