from django.db import migrations, models

def clear_plain(apps, schema_editor):
    User = apps.get_model('accounts', 'User')
    # Count-only in runbook; values are cleared, never read into logs.
    User.objects.exclude(plain_password__isnull=True).exclude(plain_password='').update(plain_password=None, must_change_password=True)

class Migration(migrations.Migration):
    dependencies = [('accounts', '0007_user_plain_password')]
    operations = [
        migrations.AddField(model_name='user', name='must_change_password', field=models.BooleanField(default=False)),
        migrations.CreateModel(name='LoginAttempt', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('username', models.CharField(db_index=True, max_length=150)),
            ('ip_address', models.CharField(blank=True, db_index=True, max_length=64)),
            ('success', models.BooleanField(default=False)),
            ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
        ], options={'db_table': 'accounts_login_attempt', 'ordering': ['-created_at']}),
        migrations.RunPython(clear_plain, migrations.RunPython.noop),
    ]
