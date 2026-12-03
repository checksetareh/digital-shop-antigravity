from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class StockMigrationTests(TransactionTestCase):
    def test_existing_catalog_and_sales_history_get_no_invented_stock(self):
        before = [("catalog", "0001_initial"), ("orders", "0002_purchase_history")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        category = old.get_model("catalog", "Category").objects.create(name="نمونه", slug="sample")
        product = old.get_model("catalog", "Product").objects.create(category=category, name="محصول", slug="demo")
        plan = old.get_model("catalog", "ProductPlan").objects.create(
            product=product, name="ماهانه", price=420000, duration_days=30,
        )
        owner = old.get_model("orders", "Customer").objects.create(telegram_id=6000000123, display_name="نمونه")
        order = old.get_model("orders", "Order").objects.create(
            customer=owner, number="migration-demo", product_name="نام قدیمی", plan_name="پلن قدیمی",
            duration_days=20, amount=350000, unit="تومان", status="confirmed",
        )
        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        new = executor.loader.project_state(latest).apps
        migrated = new.get_model("catalog", "ProductPlan").objects.get(pk=plan.pk)
        self.assertEqual((migrated.product_id, migrated.price, migrated.activation_guide), (product.pk, 420000, ""))
        historical = new.get_model("orders", "Order").objects.get(pk=order.pk)
        self.assertEqual(
            (historical.customer_id, historical.amount, historical.duration_days, historical.product_name),
            (owner.pk, 350000, 20, "نام قدیمی"),
        )
        self.assertFalse(new.get_model("catalog", "StockUnit").objects.exists())
        self.assertEqual(historical.status, "confirmed")
        self.assertIsNone(historical.reserved_until)
        self.assertIsNone(historical.attempt_key)
        self.assertIsNone(historical.plan_id)
        self.assertFalse(new.get_model("orders", "PaymentReceipt").objects.exists())
        self.assertFalse(new.get_model("orders", "DeliveryJob").objects.exists())
        self.assertFalse(new.get_model("orders", "PaymentAttempt").objects.exists())
