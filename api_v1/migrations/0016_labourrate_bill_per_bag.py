from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("api_v1", "0015_roleassignment_cover_until")]
    operations = [
        migrations.AddField(
            model_name="labourrate",
            name="bill_per_bag",
            field=models.DecimalField(blank=True, decimal_places=2,
                                      max_digits=14, null=True),
        ),
    ]
