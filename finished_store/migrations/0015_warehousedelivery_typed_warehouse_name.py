# Warehouse delivery: typed warehouse_name, no Warehouse record
# required or created (owner 2026-12-27). FK becomes nullable for
# deliveries recorded against an existing warehouse; existing rows
# backfill warehouse_name from their linked warehouse.

from django.db import migrations, models
import django.db.models.deletion


def backfill_warehouse_name(apps, schema_editor):
    WarehouseDelivery = apps.get_model('finished_store', 'WarehouseDelivery')
    for delivery in WarehouseDelivery.objects.select_related(
            'warehouse').all().iterator():
        if not (delivery.warehouse_name or '').strip() \
                and delivery.warehouse_id:
            delivery.warehouse_name = delivery.warehouse.name
            delivery.save(update_fields=['warehouse_name'])


class Migration(migrations.Migration):

    dependencies = [
        ('finished_store', '0014_warehousedelivery_driver_name_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='warehousedelivery',
            name='warehouse_name',
            field=models.CharField(
                blank=True,
                help_text='Warehouse name as typed on the delivery form',
                max_length=200),
        ),
        migrations.AlterField(
            model_name='warehousedelivery',
            name='warehouse',
            field=models.ForeignKey(
                blank=True, null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='deliveries', to='finished_store.warehouse'),
        ),
        migrations.RunPython(backfill_warehouse_name,
                             migrations.RunPython.noop),
    ]
