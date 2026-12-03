from django.db import migrations, models
from django.db.models.functions import Now


class Migration(migrations.Migration):
    dependencies = [("orders", "0004_delivery_worker")]

    operations = [
        migrations.AddField(
            model_name="deliveryjob", name="automatic_retries",
            field=models.PositiveBigIntegerField(default=0, db_default=0, verbose_name="تکرارهای خودکار"),
        ),
        # The previous schema stored eligibility time, which can move forward on retry.
        # Leave earlier queue entry times unknown and apply the default only to new jobs.
        migrations.AddField(
            model_name="deliveryjob", name="queued_at",
            field=models.DateTimeField(editable=False, null=True, verbose_name="شروع چرخهٔ تحویل"),
        ),
        migrations.AlterField(
            model_name="deliveryjob", name="queued_at",
            field=models.DateTimeField(db_default=Now(), editable=False, null=True, verbose_name="شروع چرخهٔ تحویل"),
        ),
    ]
