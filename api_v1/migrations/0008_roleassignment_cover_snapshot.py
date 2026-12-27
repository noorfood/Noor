from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("api_v1", "0007_permanentrole_rolechangerequest_rolecountline_and_more")]
    operations = [
        migrations.AddField(
            model_name="roleassignment",
            name="cover_snapshot",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
