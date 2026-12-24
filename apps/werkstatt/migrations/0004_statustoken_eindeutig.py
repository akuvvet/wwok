from django.db import migrations, models

import apps.werkstatt.models


class Migration(migrations.Migration):

    dependencies = [("werkstatt", "0003_statustoken_fuellen")]

    operations = [
        migrations.AlterField(
            model_name="reparatur",
            name="status_token",
            field=models.CharField(default=apps.werkstatt.models.neues_token, editable=False, max_length=64, unique=True, verbose_name="Statuslink-Token"),
        ),
    ]
