from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [('accounts', '0008_phase1_password_safety')]
    operations = [migrations.RemoveField(model_name='user', name='plain_password')]
