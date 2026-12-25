from django.db import migrations
from django.db.models import F


def fix_direct_sales(apps, schema_editor):
    Direct = apps.get_model("sales", "DirectSalePayment")
    # Owner 2026-12-25: direct sales have no commission; full amount is
    # company money. Correct rows snapshotted under the old rule.
    Direct.objects.all().update(
        commission_pct=0, commission_amount=0,
        expected_company_amount=F("total_sale_value"))


class Migration(migrations.Migration):
    dependencies = [("sales", "0027_directsalepayment_commission_amount_and_more")]
    operations = [migrations.RunPython(fix_direct_sales, migrations.RunPython.noop)]
