"""Disposable PostgreSQL recovery drill: manage.py test orders.benchmark_restore."""

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase, override_settings
from psycopg import sql
from psycopg.conninfo import make_conninfo

from catalog.models import Category, Product, ProductPlan, StockKeyIdentity, StockUnit
from catalog.stock import archive_units, create_stock_unit
from catalog.stock_crypto import open_payload, stock_key_identity
from catalog.tests.test_stock import make_order, make_plan
from .benchmark_load import require_test_database
from .delivery import claim_delivery, finish_delivery
from .models import Customer, DeliveryJob, Order, OrderSettlement, PaymentAttempt, PaymentReceipt
from .payment_adapters import FakeAdapter
from .payment_attempts import reconcile_attempt, start_attempt


def _client_tools():
    if os.environ.get("PG_BIN"):
        directory = Path(os.environ["PG_BIN"])
    elif executable := shutil.which("pg_dump"):
        directory = Path(executable).parent
    elif os.name == "nt":
        directory = Path(os.environ["ProgramFiles"]) / "PostgreSQL" / str(connection.pg_version // 10000) / "bin"
    else:
        raise RuntimeError("Add pg_dump and pg_restore to PATH or set PG_BIN.")
    suffix = ".exe" if os.name == "nt" else ""
    tools = tuple(directory / (name + suffix) for name in ("pg_dump", "pg_restore"))
    if not all(tool.is_file() for tool in tools):
        raise RuntimeError("Set PG_BIN to the PostgreSQL client bin directory.")
    return tools


@contextmanager
def _empty_restore_database():
    # Never replace an existing database or use a name supplied by the operator.
    name = "test_restore_" + uuid4().hex
    identifier = sql.Identifier(name)
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier))
    try:
        yield name
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def _postgres_tool(program, database, *args):
    source = connection.connection.info
    # Use the same libpq server and authentication as the test runner. Secrets
    # are never command-line arguments and CLI diagnostics aren't copied to logs.
    params = source.get_parameters()
    params.pop("password", None)
    params.pop("sslpassword", None)
    params["dbname"] = database
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "TELEGRAM_", "STOCK_", "DB_"))}
    if source.password:
        env["PGPASSWORD"] = source.password
    result = subprocess.run(
        [program, "--no-password", "--dbname", make_conninfo(**params), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, timeout=90,
    )
    if result.returncode:
        raise RuntimeError(f"{program.stem} failed with exit code {result.returncode}.")


def _snapshot(cursor):
    # Django initializes its session time zone; a fresh libpq session uses the server default.
    cursor.execute("SET TIME ZONE 'UTC'")
    models = (Category, Product, ProductPlan, Customer, Order, StockKeyIdentity, StockUnit,
              PaymentAttempt, PaymentReceipt, OrderSettlement, DeliveryJob)
    rows = {}
    for model in models:
        cursor.execute(sql.SQL("SELECT * FROM {} ORDER BY {}").format(
            sql.Identifier(model._meta.db_table), sql.Identifier(model._meta.pk.column),
        ))
        rows[model._meta.label] = cursor.fetchall()
    cursor.execute("SELECT app, name FROM django_migrations ORDER BY app, name")
    rows["migrations"] = cursor.fetchall()
    return rows


class PostgresRestoreDrill(TransactionTestCase):
    def test_orders_reservations_stock_and_outbox(self):
        require_test_database()
        dump, restore = _client_tools()
        self.assertFalse(Category.objects.exists() or Customer.objects.exists(), "Use a fresh Django test database.")
        recovery_key = Fernet.generate_key().decode("ascii")  # held separately from the archive, in memory only
        payloads = {}
        with override_settings(STOCK_MASTER_KEY=recovery_key):
            plan = make_plan("restore-drill")
            for i in range(5):
                payload = f"SYNTHETIC-RESTORE-{i}"
                unit = create_stock_unit(plan=plan, kind=StockUnit.Kind.CODE, payload=payload)
                payloads[unit.pk] = payload
            archive_units(StockUnit.objects.filter(pk=unit.pk))
            gateway = FakeAdapter(unit="ریال")
            for i in range(3):
                order = make_order(plan, f"restore-{i}", 7_880_000_000 + i)
                attempt = start_attempt(order_id=order.pk, attempt_key="fake-payment", adapter=gateway)
                if i < 2:
                    gateway.record_payment(attempt)
                    confirmed = reconcile_attempt(attempt_id=attempt.pk, adapter=gateway)
                    self.assertEqual(confirmed.status, PaymentAttempt.Status.CONFIRMED)
                if i == 0:
                    self.assertTrue(finish_delivery(claim_delivery(), message_id=100))
        order.refresh_from_db()
        self.assertTrue(order.payment_unknown and order.reserved_until)
        self.assertCountEqual(StockUnit.objects.values_list("status", flat=True),
                              ["sold", "sold", "reserved", "available", "archived"])
        self.assertCountEqual(DeliveryJob.objects.values_list("status", flat=True), ["delivered", "pending"])
        self.assertEqual(PaymentReceipt.objects.filter(outcome="applied", settled_amount=3500000).count(), 2)
        with connection.cursor() as cursor:
            expected = _snapshot(cursor)
        with TemporaryDirectory(prefix="shop-restore-") as directory, _empty_restore_database() as target:
            archive = Path(directory) / "synthetic.dump"
            _postgres_tool(dump, connection.settings_dict["NAME"], "--format=custom", "--file", archive)
            _postgres_tool(restore, target, "--single-transaction", "--exit-on-error",
                           "--no-owner", "--no-privileges", archive)
            params = connection.get_connection_params()
            params["dbname"] = target
            with psycopg.connect(**params) as restored, restored.cursor() as cursor:
                cursor.execute("SELECT current_database()")
                self.assertEqual(cursor.fetchone()[0], target)
                actual = _snapshot(cursor)
                for label in expected:
                    # A difference may contain ciphertext, a reference or a customer ID.
                    self.assertTrue(actual[label] == expected[label], f"Restored rows differ in {label}.")
                cursor.execute("SELECT id, ciphertext FROM catalog_stockunit")
                units = cursor.fetchall()
                with override_settings(STOCK_MASTER_KEY=Fernet.generate_key().decode("ascii")):
                    with self.assertRaises(ValidationError):
                        open_payload(units[0][1])
                with override_settings(STOCK_MASTER_KEY=recovery_key):
                    cursor.execute("SELECT digest FROM catalog_stockkeyidentity")
                    self.assertTrue(cursor.fetchone()[0] == stock_key_identity(), "Restore key identity differs.")
                    for unit_id, ciphertext in units:
                        self.assertTrue(open_payload(ciphertext) == payloads[unit_id], "Stock decryption failed.")
