# Labour and cleaner costs are set/edited independently
# (Sarah 2027-01-01): a rate row carries only the rate changed.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api_v1', '0017_warehouse_money_first_20261230f'),
    ]

    operations = [
        migrations.AlterField(
            model_name='labourrate',
            name='labour_per_bag',
            field=models.DecimalField(blank=True, decimal_places=2,
                                      max_digits=14, null=True),
        ),
        migrations.AlterField(
            model_name='labourrate',
            name='cleaner_per_bag',
            field=models.DecimalField(blank=True, decimal_places=2,
                                      max_digits=14, null=True),
        ),
    ]
