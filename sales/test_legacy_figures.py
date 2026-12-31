"""Legacy website figures: one custody truth everywhere.

Custody cards show Available/Pending/Total with ₦ for money; bran
has a single balance; a new price never rewrites sold direct sales
or collections; GM remittance pending means pending_md; legacy
dashboard helpers read custody stock, not old-record sums.
"""
from decimal import Decimal

from django.template.loader import render_to_string
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from sales.test_direct_sale_partial import login, make_user


class CustodyCardsTests(TestCase):
    def test_cards_show_available_pending_total_and_naira(self):
        html = render_to_string('operations/custody_cards.html', {
            'current_user': make_user('md', 'md'),
            'custody': {
                'totals': {'total_bags': 0, 'total_powder_kg': 0,
                           'total_packs': 10, 'total_bran_bags': 0},
                'balances': [
                    {'key': 'packs_in_hand', 'material': 'maize',
                     'pack_size_kg': 10, 'label': 'Packs Maize',
                     'unit': 'packs', 'available': 7, 'pending': 3,
                     'total': 10},
                    {'key': 'money_in_hand', 'material': '',
                     'label': 'Money Held', 'unit': 'naira',
                     'available': 5000, 'pending': 2000,
                     'total': 7000},
                ],
            },
        })
        self.assertIn('Available 7 packs · Pending 3 packs · Total 10 packs',
                      html)
        self.assertIn('Available ₦5,000 · Pending ₦2,000 · Total ₦7,000',
                      html)
        self.assertNotIn('naira', html)


class BranSingleBalanceTests(TestCase):
    def test_opening_bran_counts_everywhere(self):
        from api_v1.custody import bran_balance
        from api_v1.models import OpeningBalance
        from production.models import BranReceipt
        from sales.views import get_bran_balance
        raw = make_user('raw', 'store_officer', store_type='raw')
        md = make_user('md', 'md')
        BranReceipt.objects.create(
            date=timezone.localdate(), material_type='maize',
            qty_sacks=10, received_by=raw)
        OpeningBalance.objects.create(
            staff_id=raw.pk, balance_type='bran_bags', material='maize',
            quantity=Decimal('15'), delta=Decimal('5'),
            entered_by_id=md.pk)
        self.assertEqual(get_bran_balance('maize'), 15)
        self.assertEqual(get_bran_balance('maize'),
                         bran_balance('maize')['maize'])


class PricingNoRewriteTests(TestCase):
    def setUp(self):
        self.md = make_user('md', 'md')
        self.gm = make_user('gm', 'manager')
        self.sm = make_user('sm', 'sales_manager')
        self.fin = make_user('fin', 'store_officer', store_type='finished')
        self.client_md = Client()
        login(self.client_md, 'md')

    def test_new_price_does_not_rewrite_sold_or_collected(self):
        from sales.models import DirectSalePayment, SalesManagerCollection
        today = timezone.localdate()
        sale = DirectSalePayment.objects.create(
            date=today, material_type='maize', product_size='10kg',
            qty_sold=2, unit_price=Decimal('8000'),
            total_sale_value=Decimal('16000'),
            amount_received_cash=Decimal('16000'), buyer_name='Amina',
            customer_phone='08031234567', customer_location='Kano',
            payment_type='full', balance=Decimal('0'),
            recorded_by=self.gm, status='completed')
        collection = SalesManagerCollection.objects.create(
            date=today, material_type='maize', qty_sacks=3,
            store_officer=self.fin, sales_manager=self.sm,
            price_per_sack=Decimal('7000'),
            total_value=Decimal('21000'), status='accepted')
        for channel in ('company', 'sales_manager'):
            resp = self.client_md.post(reverse('pricing:new'), {
                'channel': channel, 'material_type': 'maize',
                'price_per_unit': '12000',
                'effective_from': today.isoformat(), 'notes': ''})
            self.assertEqual(resp.status_code, 302)
        sale.refresh_from_db()
        collection.refresh_from_db()
        self.assertEqual(sale.unit_price, Decimal('8000'))
        self.assertEqual(sale.total_sale_value, Decimal('16000'))
        self.assertEqual(collection.price_per_sack, Decimal('7000'))
        self.assertEqual(collection.total_value, Decimal('21000'))


class GmRemittancePendingTests(TestCase):
    def test_pending_remittance_reserves_money(self):
        from sales.models import DirectSalePayment, GMRemittance
        gm = make_user('gm', 'manager')
        DirectSalePayment.objects.create(
            date=timezone.localdate(), material_type='maize',
            product_size='10kg', qty_sold=1,
            unit_price=Decimal('10000'),
            total_sale_value=Decimal('10000'),
            amount_received_cash=Decimal('10000'), buyer_name='Amina',
            customer_phone='08031234567', customer_location='Kano',
            payment_type='full', balance=Decimal('0'),
            recorded_by=gm, status='completed')
        client = Client()
        login(client, 'gm')
        resp = client.post(reverse('sales:record_gm_remittance'), {
            'date': timezone.localdate().isoformat(),
            'amount_cash': '6000', 'amount_transfer': '0', 'notes': ''})
        self.assertEqual(resp.status_code, 302)
        remittance = GMRemittance.objects.get()
        self.assertEqual(remittance.status, 'pending_md')
        # The pending 6000 is reserved: only 4000 more can be sent.
        resp = client.post(reverse('sales:record_gm_remittance'), {
            'date': timezone.localdate().isoformat(),
            'amount_cash': '5000', 'amount_transfer': '0', 'notes': ''})
        self.assertEqual(GMRemittance.objects.count(), 1)
        self.assertContains(resp, 'available to remit')
        resp = client.get(reverse('sales:record_gm_remittance'))
        self.assertEqual(resp.context['gm_pending'], 6000.0)
        self.assertEqual(resp.context['cash_available'], 4000.0)


class LegacyHelpersCanonicalTests(TestCase):
    def test_helpers_read_custody_not_old_records(self):
        from bag_stock.models import (BagPosition, FinishedStoreStock,
                                      SalesManagerStock)
        from clean_store.views import _get_clean_store_balance
        from finished_store.views import _fg_available, _fg_balance
        from procurement.views import _get_raw_store_balance
        from sales.views import (get_company_goods_holding,
                                 get_gm_goods_holding,
                                 get_sm_goods_holding)
        sm = make_user('sm', 'sales_manager')
        gm = make_user('gm', 'manager')
        BagPosition.objects.create(material='maize', location='raw_store',
                                   bags=11)
        BagPosition.objects.create(material='maize', location='clean_store',
                                   bags=6)
        FinishedStoreStock.objects.create(material='maize',
                                          pack_size_kg=10, packs=9)
        SalesManagerStock.objects.create(officer=sm, material='maize',
                                         pack_size_kg=10, packs=4)
        SalesManagerStock.objects.create(officer=gm, material='maize',
                                         pack_size_kg=10, packs=3)
        self.assertEqual(_get_raw_store_balance('maize'), 11)
        self.assertEqual(_get_clean_store_balance('maize'), 6)
        self.assertEqual(_fg_balance('maize', '10kg'), 9)
        self.assertEqual(_fg_available('maize'), 9)
        self.assertEqual(get_sm_goods_holding(sm, 'maize'), 4)
        self.assertEqual(get_company_goods_holding(gm, 'maize'), 3)
        self.assertEqual(get_gm_goods_holding('maize'), 3)
