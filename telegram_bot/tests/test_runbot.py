import asyncio
from io import StringIO
from unittest.mock import AsyncMock, call, patch

from aiogram import Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetMe, GetWebhookInfo
from aiogram.types import User, WebhookInfo
from aiohttp_socks import ProxyConnectionError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings


FAKE_TOKEN = "123456789:TEST_ONLY_FAKE_TOKEN"


@override_settings(TELEGRAM_BOT_TOKEN=FAKE_TOKEN, TELEGRAM_PROXY_URL="")
class RunBotTests(SimpleTestCase):
    def setUp(self):
        self.output = StringIO()
        self.identity = User(id=123456789, is_bot=True, first_name="فروشگاه", username="shop_test_bot")
        self.webhook = WebhookInfo(url="", has_custom_certificate=False, pending_update_count=0)
        self.methods = []
        self.request_proxies = []
        self.request = self.enterContext(patch.object(
            AiohttpSession, "make_request", side_effect=self.telegram_reply,
        ))
        self.polling = self.enterContext(patch.object(Dispatcher, "start_polling", new_callable=AsyncMock))

    async def telegram_reply(self, bot, method, timeout=None):
        self.methods.append(type(method))
        self.request_proxies.append(bot.session.proxy)
        if isinstance(method, GetMe):
            return self.identity
        if isinstance(method, GetWebhookInfo):
            return self.webhook
        self.fail(f"Unexpected Telegram operation: {type(method).__name__}")

    def run_command(self, *args):
        call_command("runbot", *args, stdout=self.output, stderr=self.output)

    def test_check_reports_verified_username_without_consuming_updates(self):
        self.run_command("--check")

        self.assertCountEqual(self.methods, [GetMe, GetWebhookInfo])
        self.assertEqual(self.request_proxies, [None, None])
        self.polling.assert_not_awaited()
        self.assertIn("@shop_test_bot", self.output.getvalue())
        self.assertNotIn(FAKE_TOKEN, self.output.getvalue())

    def test_normal_run_starts_polling_after_successful_checks(self):
        self.run_command()

        self.assertCountEqual(self.methods, [GetMe, GetWebhookInfo])
        self.polling.assert_awaited_once()
        self.assertIn("@shop_test_bot", self.output.getvalue())

    @override_settings(ZIBAL_SANDBOX_ENABLED=True, ZIBAL_SANDBOX_BOT_USERNAME="other_test_bot")
    def test_sandbox_return_username_must_match_telegram_before_polling(self):
        with self.assertRaisesRegex(CommandError, "ZIBAL_SANDBOX_BOT_USERNAME"):
            self.run_command("--check")
        self.assertEqual(self.methods, [GetMe])
        self.polling.assert_not_awaited()

    def test_check_uses_configured_http_proxy_without_printing_credentials(self):
        proxy = "http://demo-user:demo-password@127.0.0.1:10809"
        with self.settings(TELEGRAM_PROXY_URL=proxy):
            self.run_command("--check")

        self.assertEqual(self.request_proxies, [proxy, proxy])
        self.polling.assert_not_awaited()
        self.assertNotIn("demo-user", self.output.getvalue())
        self.assertNotIn("demo-password", self.output.getvalue())

    def test_polling_uses_socks5_proxy_after_checking_through_it(self):
        proxy = "socks5://127.0.0.1:10808"
        with self.settings(TELEGRAM_PROXY_URL=proxy):
            self.run_command()

        self.assertEqual(self.request_proxies, [proxy, proxy])
        self.polling.assert_awaited_once()
        bot = self.polling.await_args.args[0]
        self.assertEqual(bot.session.proxy, proxy)

    def test_invalid_proxy_fails_before_any_request_and_hides_credentials(self):
        invalid_urls = (
            "ftp://user:secret-value@localhost:8080",
            "http://user:secret-value@:10809",
            "socks5://user:secret-value@localhost:70000",
        )
        for url in invalid_urls:
            with self.subTest(url=url), self.settings(TELEGRAM_PROXY_URL=url):
                with self.assertRaises(CommandError) as error:
                    self.run_command("--check")

                message = str(error.exception) + self.output.getvalue()
                self.assertNotIn("secret-value", message)
                self.assertNotIn(FAKE_TOKEN, message)
                self.request.assert_not_awaited()
                self.polling.assert_not_awaited()

    def test_existing_webhook_prevents_polling(self):
        self.webhook = self.webhook.model_copy(update={"url": "https://example.invalid/hook"})
        with self.assertRaisesRegex(CommandError, "(?i)webhook|وب.?هوک"):
            self.run_command()

        self.assertIn(GetWebhookInfo, self.methods)
        self.polling.assert_not_awaited()

    def test_network_error_reports_connection_problem_without_exposing_token(self):
        self.request.side_effect = TelegramNetworkError(method=GetMe(), message=f"Timeout for {FAKE_TOKEN}")
        with self.assertRaises(CommandError) as error:
            self.run_command("--check")

        self.assertRegex(str(error.exception), "اتصال|شبکه")
        self.assertNotIn(FAKE_TOKEN, str(error.exception) + self.output.getvalue())
        self.polling.assert_not_awaited()

    @override_settings(TELEGRAM_PROXY_URL="http://test-user:private-value@127.0.0.1:10809")
    def test_unreachable_proxy_reports_actionable_error_without_its_url(self):
        self.request.side_effect = ProxyConnectionError("Connection failed for test-user:private-value")
        with self.assertRaisesRegex(CommandError, "پروکسی") as error:
            self.run_command("--check")

        output = str(error.exception) + self.output.getvalue()
        self.assertNotIn("test-user", output)
        self.assertNotIn("private-value", output)
        self.polling.assert_not_awaited()

    def test_check_accepts_startup_responses_that_take_35_seconds(self):
        async def delayed_reply(bot, method, timeout=None):
            self.assertGreater(timeout if timeout is not None else bot.session.timeout, 35)
            # Let scheduled deadlines fire after 35 simulated seconds without delaying the suite.
            loop = asyncio.get_running_loop()
            with patch.object(loop, "time", return_value=loop.time() + 35):
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return await self.telegram_reply(bot, method, timeout)

        self.request.side_effect = delayed_reply
        self.run_command("--check")

        self.assertEqual(self.methods, [GetMe, GetWebhookInfo])
        self.polling.assert_not_awaited()

    def test_check_reports_telegram_wait_time_without_retrying(self):
        limited = TelegramRetryAfter(method=GetMe(), message="Too Many Requests", retry_after=47)
        self.request.side_effect = [limited, self.identity, self.webhook]
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(CommandError, "47 ثانیه"):
                self.run_command("--check")

        self.assertNotIn(call(47), sleep.await_args_list)
        self.request.assert_awaited_once()
        self.polling.assert_not_awaited()

    def test_worker_waits_for_each_limited_method_and_resumes_that_step(self):
        self.request.side_effect = [
            TelegramRetryAfter(method=GetMe(), message="Too Many Requests", retry_after=32),
            self.identity,
            TelegramRetryAfter(method=GetWebhookInfo(), message="Too Many Requests", retry_after=19),
            self.webhook,
        ]
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.run_command()

        requested = [type(request.args[1]) for request in self.request.await_args_list]
        self.assertEqual(requested, [GetMe, GetMe, GetWebhookInfo, GetWebhookInfo])
        sleep.assert_has_awaits([call(32), call(19)])
        self.polling.assert_awaited_once()
