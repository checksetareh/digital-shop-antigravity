"""Telegram HTTP session shared by polling and private delivery."""

from urllib.parse import urlsplit

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramEntityTooLarge, TelegramNetworkError
from django.core.management.base import CommandError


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
        except TelegramEntityTooLarge:
            raise
        except (ProxyConnectionError, ProxyError, ProxyTimeoutError, TelegramNetworkError):
            raise TelegramNetworkError(method=method, message="پاسخ تلگرام از طریق پروکسی دریافت نشد.") from None

    return session
