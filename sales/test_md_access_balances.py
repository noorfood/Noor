"""Tests for the MD-access, balances-in-hand and SM-report work (Nov 2026):

- The MD can open (GET) every store-level page in his responsibility
  scope; submitting (POST) stays with the role that does the work.
- Bran receipts/sales keep an honest bran balance; a sale above the
  balance is refused and records nothing.
- The SM report shows one manager's stock, sales and money to send;
  an SM sees only his own report.
- The Oversight page shows what is in each person's hands.
"""
from decimal import Decimal
from django.test import TestCase, Client
from django.urls import reverse

from production.models import BranReceipt, BrandSale
from sales.models import SalesManagerCollection, SalesManagerPayment
from sales.test_direct_sale_partial import make_user, login
from sales.views import get_bran_balance


class MdReadAccessTests(TestCase):
    def setUp(self):
        self.md = make_user('md', 'md')
        self.gm = make_user('gm', 'manager')
        self.raw = make_user('raw', 'store_officer', store_type='raw')
        self.fin = make_user('fin', 'store_officer', store_type='finished')
        self.sm1 = make_user('sm1', 'sales_manager')
        self.sm2 = make_user('sm2', 'sales_manager')
        self.client_md = Client()
        login(self.client_md, 'md')
        self.client_raw = Client()
        login(self.client_raw, 'raw')
        self.client_fin = Client()
        login(self.client_fin, 'fin')
        self.client_sm1 = Client()
        login(self.client_sm1, 'sm1')
        self.client_sm2 = Client()
        login(self.client_sm2, 'sm2')

    def test_md_can_read_store_pages_but_cannot_record(self):
        # Every store-level page in the MD's responsibility scope opens.
        for url_name in ('procurement:dashboard', 'procurement:receive',
                         'procurement:issue', 'finished_store:issue',
                         'finished_store:record_delivery',
                         'sales:record_bran_receipt'):
            resp = self.client_md.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, url_name)
        # But an MD submission is refused with the friendly denied page,
        # and nothing is recorded.
        for url_name, data in (
            ('procurement:issue', {'material_type': 'maize', 'num_bags': '1',
                                   'issued_to': 'Test', 'date': '2026-11-06'}),
            ('finished_store:issue', {'material_type': 'maize',
                                         'qty_sacks': '1', 'date': '2026-11-06'}),
            ('sales:record_bran_receipt', {'date': '2026-11-06',
                                           'material_type': 'maize',
                                           'qty': '1'}),
        ):
            resp = self.client_md.post(reverse(url_name), data)
            self.assertEqual(resp.status_code, 403, url_name)
            self.assertContains(resp, 'Access denied', status_code=403)
        self.assertEqual(BranReceipt.objects.count(), 0)
        self.assertEqual(BrandSale.objects.count(), 0)

    def test_md_cannot_create_direct_sale_or_expense_on_web(self):
        # Direct sales are created by the General Manager; the MD
        # reads only. Expenses are the opposite since 2026-12-30:
        # only the MD records them, the GM sees nothing.
        from pricing.models import OperationalExpense
        from sales.models import DirectSalePayment
        client_gm = Client()
        login(client_gm, 'gm')
        url_name = 'sales:record_direct_sale'
        resp = self.client_md.get(reverse(url_name))
        self.assertEqual(resp.status_code, 200, url_name)
        self.assertContains(resp, 'viewing as Managing Director')
        self.assertContains(resp, 'General Manager')
        resp = self.client_md.post(reverse(url_name), {
            'material_type': 'maize', 'product_size': '10kg',
            'buyer_name': 'Buyer', 'customer_phone': '08031234567',
            'customer_location': 'Kano', 'payment_type': 'full',
            'qty_sold': '1', 'amount_received_cash': '5000',
            'amount_received_transfer': '0',
            'date': '2026-11-06', 'description': 'Fuel',
            'amount': '5000', 'notes': ''})
        self.assertEqual(resp.status_code, 403, url_name)
        self.assertEqual(client_gm.get(reverse(url_name)).status_code, 200)
        self.assertEqual(DirectSalePayment.objects.count(), 0)
        # Expenses: MD records, GM is refused completely.
        self.assertEqual(
            client_gm.get(reverse('pricing:new_expense')).status_code, 403)
        resp = self.client_md.post(reverse('pricing:new_expense'), {
            'date': '2026-11-06', 'description': 'Fuel',
            'amount': '5000', 'notes': ''})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(OperationalExpense.objects.count(), 1)

    def test_md_still_cannot_open_sm_recording_forms(self):
        # The SM's own recording forms would key their figures on
        # recorded_by = the SM, so the MD cannot open them at all — his
        # window into the SM is the SM dashboard and the SM report.
        for url_name in ('sales:record_distribution',
                         'sales:record_sales_result',
                         'sales:record_sm_payment'):
            resp = self.client_md.get(reverse(url_name))
            self.assertEqual(resp.status_code, 403, url_name)

    def test_bran_receipt_sale_and_balance(self):
        # Bran is recorded by raw store and confirmed by GM on the
        # operations bran screen; the legacy direct route only
        # redirects there and completes nothing by itself.
        resp = self.client_raw.post(reverse('sales:record_bran_sale'), {
            'date': '2026-11-06', 'material_type': 'maize', 'qty': '1',
            'buyer_name': 'Buyer One', 'amount_paid': '5000'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse('operations:bran_home'))
        self.assertEqual(BrandSale.objects.count(), 0)
        resp = self.client_raw.post(reverse('sales:record_bran_receipt'), {
            'date': '2026-11-06', 'material_type': 'maize', 'qty': '10'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(get_bran_balance('maize'), 10)
        resp = self.client_raw.post(reverse('operations:bran_home'), {
            'action': 'record', 'material': 'maize',
            'customer_name': 'Buyer One', 'customer_phone': '0800',
            'bags': '6', 'note': ''})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(BrandSale.objects.count(), 0)
        from api_v1.models import BranCollection
        collection = BranCollection.objects.get()
        client_gm = Client()
        login(client_gm, 'gm')
        resp = client_gm.post(reverse('operations:bran_home'), {
            'action': 'confirm', 'collection_id': collection.pk,
            'total_amount': '30000',
            'amount_paid': '30000', 'payment_status': 'full',
            'payment_method': 'cash'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(BrandSale.objects.count(), 1)
        self.assertEqual(get_bran_balance('maize'), 4)

    def test_bran_report_reachable_by_raw_store_not_finished(self):
        BranReceipt.objects.create(date='2026-11-06', material_type='maize',
                                   qty_sacks=10, received_by=self.raw)
        BrandSale.objects.create(date='2026-11-06', material_type='maize',
                                 qty_sacks=6, buyer_name='Buyer One',
                                 price_per_sack=Decimal('5000'),
                                 total_amount=Decimal('30000'),
                                 payment_method='cash',
                                 amount_cash=Decimal('30000'),
                                 recorded_by=self.raw)
        resp = self.client_raw.get(reverse('reports:bran_sales'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Maize bran on hand')
        self.assertContains(resp, 'Bran received from milling')
        # A finished-store officer is not the raw store — denied.
        self.assertEqual(
            self.client_fin.get(reverse('reports:bran_sales')).status_code, 403)
        # The MD reads it.
        self.assertEqual(
            self.client_md.get(reverse('reports:bran_sales')).status_code, 200)

    def _make_collection(self, sm, qty=10):
        collection = SalesManagerCollection.objects.create(
            date='2026-11-06', material_type='maize', qty_sacks=qty,
            store_officer=self.fin, sales_manager=sm,
            price_per_sack=Decimal('8500'),
            total_value=Decimal('8500') * qty, status='accepted')
        # Canonical custody: packs in hand + company money from a
        # reported sale of the same value still to send.
        from bag_stock.models import SalesManagerStock
        from commerce.models import ReportedSale
        SalesManagerStock.objects.create(
            officer=sm, material='maize', pack_size_kg=10, packs=qty)
        sale = ReportedSale.objects.create(
            date='2026-11-06', material='maize', pack_size_kg=Decimal('10'),
            packs=qty, unit_price=Decimal('8500'),
            total=Decimal('8500') * qty, buyer='Buyer', recorded_by=sm)
        ReportedSale.objects.filter(pk=sale.pk).update(
            commission_amount=Decimal('0'),
            expected_company_amount=Decimal('8500') * qty)
        return collection

    def test_sm_report_shows_own_data_only(self):
        self._make_collection(self.sm1, qty=10)
        # SM1 sees his own report: 10 sacks and ₦85,000 to send.
        resp = self.client_sm1.get(reverse('sales:sm_report'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '10 bags')
        self.assertContains(resp, '85,000')
        # SM2 cannot see SM1's report — even with ?sm=, he is forced
        # back to his own (empty) report.
        resp = self.client_sm2.get(
            reverse('sales:sm_report') + f'?sm={self.sm1.pk}')
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '85,000')
        # The GM and the MD can pick SM1's report.
        gm_client = Client()
        login(gm_client, 'gm')
        resp = gm_client.get(
            reverse('sales:sm_report') + f'?sm={self.sm1.pk}')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '85,000')
        resp = self.client_md.get(
            reverse('sales:sm_report') + f'?sm={self.sm1.pk}')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '85,000')

    def test_oversight_shows_holdings_for_md_not_gm(self):
        self._make_collection(self.sm1, qty=10)
        resp = self.client_md.get(reverse('reports:oversight'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'What is in each person')
        self.assertContains(resp, 'Test sm1')
        self.assertContains(resp, 'Money to send to the company')
        # Oversight is the MD's hub — the GM is denied.
        gm_client = Client()
        login(gm_client, 'gm')
        self.assertEqual(
            gm_client.get(reverse('reports:oversight')).status_code, 403)

    def test_sm_dashboard_has_duty_buttons_and_money(self):
        self._make_collection(self.sm1, qty=10)
        resp = self.client_sm1.get(reverse('sales:dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Record a sale')
        self.assertContains(resp, 'My report')
        self.assertContains(resp, 'Record payment to company')
        self.assertContains(resp, 'Money to send to the company')
        self.assertContains(resp, '85,000')
