import importlib.util
import os
import subprocess
import sys
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from .environment import env_bool, env_list, required_env


class EnvironmentTests(SimpleTestCase):
    def test_release_profiles_choose_separate_files_and_secure_cookies(self):
        for profile in ("staging", "production"):
            env = {"SHOP_ENVIRONMENT": profile, "DJANGO_ALLOWED_HOSTS": "admin.example.test",
                   "DJANGO_SECRET_KEY": "fixture", "DB_NAME": "fixture", "DB_USER": "fixture"}
            with self.subTest(profile=profile), patch.dict(os.environ, env, clear=True), patch("dotenv.load_dotenv") as load:
                spec = importlib.util.spec_from_file_location("config._release_settings", settings.BASE_DIR / "config/settings.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self.assertEqual(load.call_args.args[0], settings.BASE_DIR / f".env.{profile}")
                self.assertTrue(module.SECURE_SSL_REDIRECT and module.CSRF_COOKIE_SECURE and module.SESSION_COOKIE_SECURE)
                self.assertFalse(module.DEBUG or module.PAYMENTS_ENABLED)

    def test_deployment_fails_closed_for_typo_missing_file_and_debug(self):
        env = {"DJANGO_SECRET_KEY": "fixture", "DB_NAME": "fixture", "DB_USER": "fixture",
               "DJANGO_ALLOWED_HOSTS": "admin.example.test", "SHOP_ENVIRONMENT": "staging"}
        with TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "settings.env"
            for change in ({"SHOP_ENVIRONMENT": "unknown"}, {"SHOP_ENV_FILE": str(explicit)}, {"DJANGO_DEBUG": "True"}):
                with patch.dict(os.environ, env | change, clear=True), patch("dotenv.load_dotenv"):
                    spec = importlib.util.spec_from_file_location("config._bad_release", settings.BASE_DIR / "config/settings.py")
                    with self.assertRaises(ImproperlyConfigured):
                        spec.loader.exec_module(importlib.util.module_from_spec(spec))

    def test_missing_required_value_does_not_expose_secrets(self):
        with patch.dict(os.environ, {"PRIVATE_SETTING": " "}):
            with self.assertRaisesMessage(ImproperlyConfigured, "PRIVATE_SETTING"):
                required_env("PRIVATE_SETTING")

    def test_boolean_parser_does_not_treat_false_string_as_true(self):
        for value, expected in [("False", False), ("0", False), ("true", True), ("1", True)]:
            with self.subTest(value=value), patch.dict(os.environ, {"TEST_FLAG": value}):
                self.assertIs(env_bool("TEST_FLAG"), expected)

    def test_invalid_boolean_error_does_not_echo_value(self):
        with patch.dict(os.environ, {"TEST_FLAG": "private-value"}):
            with self.assertRaises(ImproperlyConfigured) as error:
                env_bool("TEST_FLAG")
        self.assertNotIn("private-value", str(error.exception))

    def test_hosts_ignore_whitespace_and_empty_entries(self):
        with patch.dict(os.environ, {"TEST_HOSTS": "localhost, , 127.0.0.1,"}):
            self.assertEqual(env_list("TEST_HOSTS"), ["localhost", "127.0.0.1"])

    def test_postgres_environment_and_payment_lock(self):
        environment = {
            "DJANGO_SECRET_KEY": "test-only-key",
            "DJANGO_DEBUG": "False",
            "DB_NAME": "example_database",
            "DB_USER": "example_user",
            "DB_PASSWORD": "example-password",
            "DB_HOST": "db.example.test",
            "DB_PORT": "5433",
            "PAYMENTS_ENABLED": "True",
        }
        with patch.dict(os.environ, environment, clear=True), patch("dotenv.load_dotenv") as load:
            spec = importlib.util.spec_from_file_location(
                "config._settings_under_test", settings.BASE_DIR / "config" / "settings.py"
            )
            isolated_settings = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(isolated_settings)
            configured = vars(isolated_settings)
        load.assert_called_once_with(
            configured["BASE_DIR"] / ".env", override=False, encoding="utf-8-sig"
        )
        database = configured["DATABASES"]["default"]
        self.assertEqual(database["ENGINE"], "django.db.backends.postgresql")
        for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT"):
            self.assertEqual(database[key], environment[f"DB_{key}"])
        self.assertFalse(configured["DEBUG"])
        self.assertFalse(configured["PAYMENTS_ENABLED"])
        self.assertEqual(configured["TELEGRAM_BOT_TOKEN"], "")
        self.assertEqual(configured["BOT_STORE_NAME"], "فروشگاه دیجیتال")
        self.assertEqual(configured["BOT_WEBSITE_URL"], "")
        self.assertEqual(configured["BOT_SUPPORT_URL"], "")

    def test_django_starts_without_telegram_token(self):
        # Use the current .venv interpreter and synthetic settings only. Never
        # import bot runtime libraries or connect to Telegram during startup.
        environment = os.environ.copy()
        environment.update({
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_SECRET_KEY": "test-only-key",
            "DJANGO_DEBUG": "False",
            "DB_NAME": "example_database",
            "DB_USER": "example_user",
            "TELEGRAM_BOT_TOKEN": "",
            "ZIBAL_SANDBOX_ENABLED": "False",
            "PAYMENTS_ENABLED": "True",
            "STORE_NAME": "نام قبلی",
            "BOT_STORE_NAME": "فروشگاه آزمایشی",
            "BOT_WEBSITE_URL": " https://shop.example.com/store ",
            "BOT_SUPPORT_URL": " https://t.me/ExampleHelp ",
        })
        result = subprocess.run(
            [sys.executable, "-c", (
                "import sys; import django; django.setup(); "
                "from django.conf import settings; "
                "from django.core.checks import run_checks; "
                "assert not settings.TELEGRAM_BOT_TOKEN; "
                "assert settings.PAYMENTS_ENABLED is False; "
                "assert settings.BOT_STORE_NAME == 'فروشگاه آزمایشی'; "
                "assert settings.BOT_WEBSITE_URL == 'https://shop.example.com/store'; "
                "assert settings.BOT_SUPPORT_URL == 'https://t.me/ExampleHelp'; "
                "assert 'aiogram' not in sys.modules; "
                "assert not run_checks()"
            )],
            cwd=settings.BASE_DIR,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        # Do not echo a child process's environment or diagnostic settings.
        self.assertEqual(result.returncode, 0, "Django startup check failed.")

    def test_admin_login_loads_without_bot(self):
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)

    def test_cookie_names_and_admin_branding_are_isolated_from_sibling_panel(self):
        self.assertEqual(settings.SESSION_COOKIE_NAME, "agy_sessionid")
        self.assertEqual(settings.CSRF_COOKIE_NAME, "agy_csrftoken")
        with self.settings(BOT_STORE_NAME="فروشگاه دیجیتال (Antigravity)"):
            response = self.client.get("/admin/login/")
        self.assertContains(response, "فروشگاه دیجیتال (Antigravity)")
        self.assertIn("agy_csrftoken", response.cookies)

    def test_invalid_cookie_prefix_is_rejected(self):
        env = {
            "DJANGO_SECRET_KEY": "fixture",
            "DB_NAME": "fixture",
            "DB_USER": "fixture",
            "DJANGO_COOKIE_PREFIX": "bad prefix!",
        }
        with patch.dict(os.environ, env, clear=True), patch("dotenv.load_dotenv"):
            spec = importlib.util.spec_from_file_location("config._bad_cookie", settings.BASE_DIR / "config/settings.py")
            with self.assertRaises(ImproperlyConfigured):
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
