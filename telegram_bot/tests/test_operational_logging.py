import io
import logging
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Update
from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from config.operations import observe
from telegram_bot.delivery_worker import process_one
from telegram_bot.handlers import create_dispatcher


class OperationalLogTests(SimpleTestCase):
    secret = "synthetic-private-text-should-never-be-logged"

    def test_polling_failure_logs_only_fixed_event_outcome_and_duration(self):
        bot = Bot("12345:test")
        update = Update.model_validate({
            "update_id": 11, "message": {
                "message_id": 5, "date": 1700000000, "chat": {"id": 21, "type": "private"},
                "from": {"id": 21, "is_bot": False, "first_name": self.secret}, "text": "/start",
            },
        }, context={"bot": bot})
        sdk = io.StringIO()
        handler = logging.getLogger("aiogram").handlers[0]
        with patch.object(handler, "stream", sdk), self.assertLogs("shop.operations", "ERROR") as logs:
            with patch("telegram_bot.handlers.read_menu", new=AsyncMock(side_effect=RuntimeError(self.secret))):
                async_to_sync(create_dispatcher()._process_update)(bot, update)
        self.assertRegex(logs.output[0], r"event=bot\.start outcome=error duration_ms=\d")
        self.assertEqual(sdk.getvalue().strip(), "event=telegram.runtime level=ERROR")
        self.assertNotIn(self.secret, str(logs.output))
        self.assertIsNone(logs.records[0].exc_info)

    def test_unknown_update_does_not_pass_raw_contents_to_sdk_warning(self):
        bot = Bot("12345:test")
        update = Update.model_validate({"update_id": 12, "future_event": self.secret}, context={"bot": bot})
        with warnings.catch_warnings(record=True) as caught, self.assertLogs("shop.operations", "WARNING") as logs:
            warnings.simplefilter("always")
            async_to_sync(create_dispatcher().feed_update)(bot, update)
        self.assertIn("event=telegram.unknown_update", logs.output[0])
        self.assertNotIn(self.secret, str(logs.output))
        self.assertFalse(any(self.secret in str(w.message) for w in caught))

    def test_worker_logs_numeric_order_id_and_masks_unexpected_sdk_errors(self):
        lease = SimpleNamespace(order_id=71, attempts=1)
        with (
            patch("telegram_bot.delivery_worker.claim_delivery", return_value=lease),
            patch("telegram_bot.delivery_worker.load_delivery", return_value=object()),
            patch("telegram_bot.delivery_worker._send", new=AsyncMock(side_effect=ValueError(self.secret))),
            patch("telegram_bot.delivery_worker.fail_delivery", return_value=True),
            self.assertLogs("shop.operations", "ERROR") as logs,
        ):
            self.assertTrue(async_to_sync(process_one)(None))
        self.assertIn("event=worker.delivery outcome=invalid_response duration_ms=", logs.output[0])
        self.assertIn("order_id=71", logs.output[0])
        self.assertNotIn(self.secret, str(logs.output))
        with patch("telegram_bot.delivery_worker.claim_delivery", return_value=None), self.assertNoLogs("shop.operations"):
            self.assertFalse(async_to_sync(process_one)(None))

    def test_business_rejection_propagates_without_logging_its_text(self):
        with self.assertLogs("shop.operations", "INFO") as logs, self.assertRaises(ValidationError):
            with observe("checkout.reserve", expected=(ValidationError,)):
                raise ValidationError(self.secret)
        self.assertEqual(logs.records[0].levelno, logging.INFO)
        self.assertIn("outcome=rejected", logs.output[0])
        self.assertNotIn(self.secret, logs.output[0])
