import importlib.util
import os
import subprocess
import sys
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from .environment import env_bool, env_list, required_env


class EnvironmentTests(SimpleTestCase):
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
