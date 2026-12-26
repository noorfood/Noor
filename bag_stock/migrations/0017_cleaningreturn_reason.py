from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('bag_stock', '0016_review_status_normal')]
    operations = [
        migrations.AddField(model_name='cleaningreturn', name='reason', field=models.CharField(blank=True, max_length=500)),
    ]
