"""Domain-partition fixes (2026-12-27): no phantom credit, money
caps, owning-role name adding, cost validation, warehouse typed
names, public receipt verified field, no invented report costs."""
import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from bag_stock import services
from bag_stock.models import (FinishedHandover, FinishedStoreStock,
                              SalesGoodsHandover)
from commerce.services import report_money_handover
from ledger.models import ReceiptCode
from masterdata.services import create_with_duplicate_check
from pricing.models import PackagingCostConfig


def user(name, role, store_type=''):
    return User.objects.create(username=name, full_name=name, role=role,
                               store_type=store_type, status='active')


class PhantomCreditTests(TestCase):
    def setUp(self):
        self.prod = user('df_prod', 'production_officer')
        self.store = user('df_store', 'store_officer', 'finished')
        self.sm = user('df_sm', 'sales_manager')
        self.today = timezone.localdate()

    def test_receive_finished_without_sender_stock_blocked(self):
        obj = FinishedHandover.objects.create(
            date=self.today, material='maize', pack_size_kg=10, packs=5,
            sent_by=self.prod, recipient=self.store)
        with self.assertRaises(ValidationError):
            services.receive_finished(handover_id=obj.pk, actor=self.store,
                                      key=uuid.uuid4(), packs=5, is_final=True)
        self.assertFalse(FinishedStoreStock.objects.exists())

    def test_decide_sales_goods_without_store_stock_blocked(self):
        obj = SalesGoodsHandover.objects.create(
            date=self.today, material='maize', pack_size_kg=10, packs=5,
            sent_by=self.store, recipient=self.sm)
        with self.assertRaises(ValidationError):
            services.decide_sales_goods(handover_id=obj.pk, actor=self.sm,
                                        accept=True)
        obj.refresh_from_db()
        self.assertEqual(obj.status, 'pending')


class MoneyCapTests(TestCase):
    def test_handover_over_held_blocked(self):
        sm = user('df_sm2', 'sales_manager')
        gm = user('df_gm', 'manager')
        with self.assertRaises(ValidationError):
            report_money_handover(actor=sm, recipient_id=gm.pk, key=uuid.uuid4(),
                                  date=timezone.localdate(), method='cash',
                                  amount='100')
        with self.assertRaises(ValidationError):
            report_money_handover(actor=gm, recipient_id=user('df_md', 'md').pk,
                                  key=uuid.uuid4(), date=timezone.localdate(),
                                  method='cash', amount='100')


class MasterdataTests(TestCase):
    def test_owning_role_and_retired_kinds(self):
        raw = user('df_raw', 'store_officer', 'raw')
        fin = user('df_fin', 'store_officer', 'finished')
        prod = user('df_prod2', 'production_officer')
        rec, created = create_with_duplicate_check('supplier', 'Supplier One', actor=raw)
        self.assertTrue(created)
        with self.assertRaises(ValidationError):
            create_with_duplicate_check('supplier', 'Supplier Two', actor=fin)
        with self.assertRaises(ValidationError):
            create_with_duplicate_check('machine', 'Mill 1', actor=prod)
        with self.assertRaises(ValidationError):
            create_with_duplicate_check('warehouse', 'Kano', actor=fin)
        with self.assertRaises(ValidationError):
            create_with_duplicate_check('customer', '  ', actor=raw)


class PricingAndWarehouseTests(TestCase):
    def test_zero_cost_config_refused(self):
        md = user('df_md2', 'md')
        with self.assertRaises(ValidationError):
            PackagingCostConfig.objects.create(
                cost_per_sack=0, nylon_cost_per_piece=10,
                effective_from=timezone.localdate(), created_by=md)

    def test_warehouse_delivery_requires_typed_names(self):
        from finished_store.models import WarehouseDelivery
        fin = user('df_fin2', 'store_officer', 'finished')
        with self.assertRaises(ValidationError):
            WarehouseDelivery.objects.create(
                warehouse_name='', state='', delivery_name='Run',
                supply_to='Musa', supply_to_phone='0803', quantity=5,
                date=timezone.localdate(), recorded_by=fin)
        with self.assertRaises(ValidationError):
            WarehouseDelivery.objects.create(
                warehouse_name='Kano Warehouse', state='Kano State',
                delivery_name='Run', supply_to='Musa',
                supply_to_phone='0803', quantity=5,
                date=timezone.localdate(), recorded_by=fin)  # no driver


class LedgerAndReportsTests(TestCase):
    def test_public_receipt_verified_field_only(self):
        r = ReceiptCode.objects.create(reference='REF-1', status='confirmed',
                                       quantity=Decimal('5'))
        resp = self.client.get(reverse('ledger:public_receipt', args=[r.code]))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(set(data), {'reference', 'status', 'quantity',
                                     'date', 'verified'})
        self.assertTrue(data['verified'])

    def test_no_invented_yield_or_cost(self):
        from reports.utils import get_material_consumption_metrics
        metrics = get_material_consumption_metrics('maize')
        self.assertIsNone(metrics['yield_factor'])
        self.assertIsNone(metrics['clean_unit_cost'])
        self.assertFalse(metrics['has_cost_data'])
