"""Opt-in local load scenarios: manage.py test orders.benchmark_load --parallel 1."""

import base64
import json
import logging
import os

from django.db import connection
from django.test import TransactionTestCase, override_settings


def require_test_database():
    """Validate the *connected* disposable database before any load fixture writes."""
    expected = connection.settings_dict["TEST"]["NAME"] or "test_" + os.environ["DB_NAME"]
    if connection.vendor != "postgresql" or connection.in_atomic_block or expected == os.environ["DB_NAME"]:
        raise RuntimeError("The workload requires a separate PostgreSQL test database in autocommit mode.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        if cursor.fetchone()[0] != expected:
            raise RuntimeError("The connected database is not the configured Django test database.")


@override_settings(
    DEBUG=False, TELEGRAM_BOT_TOKEN="", TELEGRAM_PROXY_URL="", BOT_WEBSITE_URL="", BOT_SUPPORT_URL="",
    BOT_STORE_NAME="فروشگاه آزمایشی", STORE_CREDIT_ENABLED=True, PAYMENTS_ENABLED=False,
    STOCK_MASTER_KEY=base64.urlsafe_b64encode(b"l" * 32).decode(), RESERVATION_TTL_MINUTES=10,
)
class StoreLoad(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        log = logging.getLogger("shop.operations")
        self.addCleanup(log.setLevel, log.level)
        log.setLevel(logging.WARNING)

    def report(self, scenario, result):
        print(f"SHOP_LOAD {scenario} " + json.dumps(result, ensure_ascii=True, allow_nan=False), flush=True)

    def test_reads(self):
        from .load_reads import run_read_load

        report = run_read_load()
        self.report("reads", report)
        for phase in report["phases"]:
            self.assertEqual(phase["routes"]["all"]["errors"], 0, phase["phase"])

    def test_transactions(self):
        from .load_transactions import run_transactions

        report = run_transactions()
        self.report("transactions", report)
        for scenario in ("two_buyers", "hundred_buyers"):
            self.assertEqual(report[scenario]["technical_errors"], 0, scenario)

    def test_worker(self):
        from .load_delivery import run_delivery_load

        self.report("delivery", run_delivery_load())

    def test_worker_process_restart(self):
        from .load_delivery import run_worker_restart

        self.report("process_restart", run_worker_restart())
