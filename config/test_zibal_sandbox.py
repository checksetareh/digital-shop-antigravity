import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.test import SimpleTestCase, override_settings

from .zibal_sandbox import parse_id, require_sandbox


@override_settings(
    SHOP_ENVIRONMENT="staging",
    ZIBAL_SANDBOX_ENABLED=True,
    ZIBAL_SANDBOX_MERCHANT="zibal",
    ZIBAL_SANDBOX_PLAN_ID=13,
    ZIBAL_SANDBOX_TESTER_IDS=frozenset({6789}),
    ZIBAL_SANDBOX_BOT_ID=12345,
    ZIBAL_SANDBOX_BOT_USERNAME="ExampleSandboxBot",
    TELEGRAM_BOT_TOKEN="12345:synthetic",
    ZIBAL_SANDBOX_CALLBACK_URL="https://staging.example.test/payments/zibal/return/",
    ALLOWED_HOSTS=["staging.example.test"],
)
class ZibalSandboxSettingsTests(SimpleTestCase):
    def setUp(self):
        database = connections["default"].settings_dict["NAME"]
        self.enterContext(override_settings(ZIBAL_SANDBOX_DB_NAME=database))

    def test_staging_and_development_require_matching_database_and_bot(self):
        for profile in ("development", "staging"):
            with self.subTest(profile=profile), override_settings(SHOP_ENVIRONMENT=profile):
                require_sandbox()
        for changed in (
            {"SHOP_ENVIRONMENT": "production"},
            {"ZIBAL_SANDBOX_ENABLED": False},
            {"ZIBAL_SANDBOX_MERCHANT": "example-real-merchant"},
            {"ZIBAL_SANDBOX_DB_NAME": "different-synthetic-database"},
            {"ZIBAL_SANDBOX_BOT_ID": 12346},
            {"ZIBAL_SANDBOX_BOT_USERNAME": "invalid/path"},
            {"TELEGRAM_BOT_TOKEN": ""},
            {"ZIBAL_SANDBOX_PLAN_ID": None},
            {"ZIBAL_SANDBOX_TESTER_IDS": frozenset()},
        ):
            with self.subTest(setting=next(iter(changed))), override_settings(**changed):
                with self.assertRaises(ImproperlyConfigured) as failure:
                    require_sandbox()
                self.assertNotIn("example-real-merchant", str(failure.exception))
                self.assertNotIn("12345:synthetic", str(failure.exception))

    def test_only_https_return_route_on_a_configured_host(self):
        for url in (
            "http://staging.example.test/payments/zibal/return/",
            "https://elsewhere.example.test/payments/zibal/return/",
            "https://user:secret@staging.example.test/payments/zibal/return/",
            "https://staging.example.test/admin/",
            "https://staging.example.test/payments/zibal/return/?trackId=test",
            "https://staging.example.test/payments/zibal/return/#test",
            "https://staging.example.test:65536/payments/zibal/return/",
        ):
            with self.subTest(url=url), override_settings(ZIBAL_SANDBOX_CALLBACK_URL=url):
                with self.assertRaises(ImproperlyConfigured) as failure:
                    require_sandbox()
                self.assertNotIn(url, str(failure.exception))
        with override_settings(ALLOWED_HOSTS=["*"]):
            with self.assertRaises(ImproperlyConfigured):
                require_sandbox()

    def test_numeric_id_parser_bounds(self):
        self.assertEqual(parse_id("7000000012", "ID"), 7000000012)
        for invalid in ("", "0", "-7", "+7", "tester", "9223372036854775808"):
            with self.subTest(value=invalid), self.assertRaises(ImproperlyConfigured):
                parse_id(invalid, "ID")

    def test_enabled_profile_is_validated_during_django_startup(self):
        env = {
            key: os.environ[key] for key in ("SystemRoot", "PATH", "TEMP", "TMP") if key in os.environ
        }
        env.update(
            DJANGO_SETTINGS_MODULE="config.settings", SHOP_ENVIRONMENT="staging",
            DJANGO_ALLOWED_HOSTS="staging.example.test", DJANGO_SECRET_KEY="synthetic",
            DB_NAME="synthetic_staging", DB_USER="fixture", TELEGRAM_BOT_TOKEN="12345:synthetic",
            ZIBAL_SANDBOX_ENABLED="True", ZIBAL_SANDBOX_MERCHANT="zibal",
            ZIBAL_SANDBOX_DB_NAME="synthetic_staging", ZIBAL_SANDBOX_PLAN_ID="13",
            ZIBAL_SANDBOX_TESTER_IDS="6789,7000000012", ZIBAL_SANDBOX_BOT_ID="12345",
            ZIBAL_SANDBOX_BOT_USERNAME="ExampleSandboxBot",
            ZIBAL_SANDBOX_CALLBACK_URL=settings.ZIBAL_SANDBOX_CALLBACK_URL,
        )
        with TemporaryDirectory() as folder:
            profile = Path(folder) / "staging.env"
            profile.touch()
            env["SHOP_ENV_FILE"] = str(profile)
            for merchant, expect_ok in (("zibal", True), ("invalid-merchant", False)):
                with self.subTest(expect_ok=expect_ok):
                    result = subprocess.run(
                        [sys.executable, "-c", "import django; django.setup()"],
                        env={**env, "ZIBAL_SANDBOX_MERCHANT": merchant}, cwd=settings.BASE_DIR,
                        capture_output=True, timeout=30,
                    )
                    self.assertEqual(result.returncode == 0, expect_ok)
                    if not expect_ok:
                        self.assertIn(b"ZIBAL_SANDBOX_MERCHANT", result.stderr)
                        self.assertNotIn(b"invalid-merchant", result.stderr)
                        self.assertNotIn(b"12345:synthetic", result.stderr)
