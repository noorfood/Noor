"""Website parity: custody cards, bran, view-as, corrections, GM goods."""
import uuid
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from api_v1.models import BranCollection, RecordCorrection
from audit.models import AuditLog
from bag_stock.models import (FinishedProductionStock, MillingRecord,
                              PackagingRecord, PowderHolding,
                              ProductionHolding, SalesManagerStock)
from pricing.models import OperationalExpense
from production.models import BrandSale, BranReceipt


def key():
    return str(uuid.uuid4())


class WebParityTests(TestCase):
    def setUp(self):
        self.users, self.clients = {}, {}
        for name, role, store in [
                ('raw', 'store_officer', 'raw'),
                ('prod', 'production_officer', None),
                ('store', 'store_officer', 'finished'),
                ('sales', 'sales_manager', None),
                ('gm', 'manager', None), ('md', 'md', None)]:
            u = User(username='parity_' + name, full_name='Test ' + name,
                     role=role, store_type=store, status='active')
            u.set_password('fictional-test-only-983!')
            u.save()
            c = Client()
            r = c.post(reverse('login'), {'username': u.username,
                       'password': 'fictional-test-only-983!'})
            self.assertEqual(r.status_code, 302, name)
            self.users[name], self.clients[name] = u, c
        self.today = timezone.localdate().isoformat()

    def test_dashboard_balances_every_role_incl_gm_goods(self):
        u = self.users
        ProductionHolding.objects.create(officer=u['prod'], material='maize', bags=7)
        ProductionHolding.objects.create(officer=u['prod'], material='wheat', bags=3)
        PowderHolding.objects.create(officer=u['prod'], material='maize', kg=415)
        FinishedProductionStock.objects.create(
            officer=u['prod'], material='wheat', pack_size_kg=10, packs=9)
        SalesManagerStock.objects.create(
            officer=u['gm'], material='maize', pack_size_kg=10, packs=12)
        SalesManagerStock.objects.create(
            officer=u['gm'], material='wheat', pack_size_kg=10, packs=4)
        BranReceipt.objects.create(date=self.today, material_type='maize',
                                   qty_sacks=20, received_by=u['raw'])

        r = self.clients['prod'].get(reverse('operations:home'))
        self.assertContains(r, 'In your hands')
        self.assertContains(r, 'Clean Maize')
        self.assertContains(r, 'Flour Maize')
        self.assertContains(r, 'Packs Wheat')

        r = self.clients['gm'].get('/reports/dashboard/')
        self.assertContains(r, 'Goods Maize')
        self.assertContains(r, '12')
        self.assertContains(r, 'Manager Maize')  # GM: no bran cards

        r = self.clients['raw'].get(reverse('operations:home'))
        self.assertContains(r, 'Bran Maize')
        r = self.clients['store'].get(reverse('operations:finished_home'))
        self.assertContains(r, 'Packs Maize')
        r = self.clients['sales'].get(reverse('operations:sales_goods_home'))
        self.assertContains(r, 'Packs Maize')
        r = self.clients['md'].get('/reports/dashboard/')
        self.assertContains(r, 'In your hands')

    def test_balance_history_total_and_tally(self):
        u = self.users
        ProductionHolding.objects.create(officer=u['prod'], material='maize', bags=5)
        r = self.clients['prod'].post(reverse('operations:milling'), {
            'request_key': key(), 'date': self.today, 'material': 'maize',
            'shift': 'morning', 'bags': '5', 'input_weight_kg': '',
            'powder_kg': '415', 'powder_bags': '', 'machine': ''})
        self.assertEqual(r.status_code, 302, r.content[:800])
        self.assertTrue(MillingRecord.objects.exists())
        r = self.clients['prod'].get(reverse('operations:balance_history'),
            {'key': 'milled_flour', 'material': 'maize'})
        self.assertContains(r, '415')
        self.assertContains(r, 'Milling Maize')
        # other staff cannot open someone else's balance
        r = self.clients['sales'].get(reverse('operations:balance_history'),
            {'key': 'milled_flour', 'material': 'maize',
             'staff_id': u['prod'].pk})
        self.assertEqual(r.status_code, 403)

    def test_milling_packaging_web_validation_matches_api(self):
        u = self.users
        ProductionHolding.objects.create(officer=u['prod'], material='wheat', bags=10)
        # low flour (<90% of 83/bag) recorded + flagged needs_review
        r = self.clients['prod'].post(reverse('operations:milling'), {
            'request_key': key(), 'date': self.today, 'material': 'wheat',
            'shift': 'morning', 'bags': '5', 'input_weight_kg': '',
            'powder_kg': '300', 'powder_bags': '', 'machine': ''})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(MillingRecord.objects.get().review_status,
                         'needs_review')
        # Packaging flour is locked at packs x size (8 x 10 = 80kg);
        # a client flour figure is ignored and there is no tier.
        r = self.clients['prod'].post(reverse('operations:packaging'), {
            'request_key': key(), 'date': self.today, 'material': 'wheat',
            'shift': 'morning', 'powder_used_kg': '81',
            'powder_used_bags': '', 'packs': '8', 'pack_size_kg': '10',
            'note': ''})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(PackagingRecord.objects.exists())
        # A higher client flour figure changes nothing.
        r = self.clients['prod'].post(reverse('operations:packaging'), {
            'request_key': key(), 'date': self.today, 'material': 'wheat',
            'shift': 'morning', 'powder_used_kg': '82',
            'powder_used_bags': '', 'packs': '8', 'pack_size_kg': '10',
            'note': 'small spillage'})
        self.assertEqual(r.status_code, 302, r.content[:800])
        rec = PackagingRecord.objects.order_by('-id').first()
        self.assertEqual(rec.review_status, 'normal')
        self.assertEqual(str(rec.powder_used_kg), '80.00')
        # form labels/helpers present
        r = self.clients['prod'].get(reverse('operations:milling'))
        self.assertContains(r, 'Bags used')
        self.assertContains(r, 'bags × 83 kg')

    def test_bran_flow_and_gm_expenses(self):
        u = self.users
        BranReceipt.objects.create(date=self.today, material_type='maize',
                                   qty_sacks=20, received_by=u['raw'])
        r = self.clients['raw'].post(reverse('operations:bran_home'), {
            'action': 'record', 'material': 'maize',
            'customer_name': 'Fictional Buyer', 'customer_phone': '0800',
            'bags': '6', 'note': ''})
        self.assertEqual(r.status_code, 302)
        c = BranCollection.objects.get()
        self.assertEqual(c.status, 'pending_gm')
        self.assertFalse(BrandSale.objects.exists())
        # store officer cannot confirm own collection
        r = self.clients['raw'].post(reverse('operations:bran_home'), {
            'action': 'confirm', 'collection_id': c.pk,
            'amount_paid': '3000', 'payment_status': 'partial'})
        self.assertEqual(r.status_code, 403)
        r = self.clients['gm'].post(reverse('operations:bran_home'), {
            'action': 'confirm', 'collection_id': c.pk,
            'total_amount': '6000',
            'amount_paid': '3000', 'payment_status': 'partial',
            'payment_method': 'cash'})
        self.assertEqual(r.status_code, 302)
        c.refresh_from_db()
        self.assertEqual(c.status, 'confirmed')
        self.assertTrue(BrandSale.objects.exists())
        # Expenses are MD-only (Sarah 2026-12-30): GM sees nothing.
        OperationalExpense.objects.create(
            date=self.today, description='MD expense', amount=Decimal('100'),
            recorded_by=u['md'])
        r = self.clients['gm'].post(reverse('pricing:new_expense'), {
            'date': self.today, 'description': 'GM fuel', 'amount': '5000',
            'notes': ''})
        self.assertEqual(r.status_code, 403)
        r = self.clients['gm'].get(reverse('pricing:expenses'))
        self.assertEqual(r.status_code, 403)
        # Large MD expense with no photo: saves, complete at once.
        r = self.clients['md'].get(reverse('pricing:new_expense'))
        self.assertContains(r, 'photo is optional')
        self.assertContains(r, 'Save expense')
        self.assertNotContains(r, 'approve or reject')
        r = self.clients['md'].post(reverse('pricing:new_expense'), {
            'date': self.today, 'description': 'MD fuel', 'amount': '50000',
            'notes': ''})
        self.assertEqual(r.status_code, 302, r.content[:800])
        exp = OperationalExpense.objects.get(description='MD fuel')
        self.assertEqual(exp.status, 'approved')
        self.assertEqual(exp.attachment_id, '')
        # With a photo attached it is kept, still complete.
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.clients['md'].post(reverse('pricing:new_expense'), {
            'date': self.today, 'description': 'MD repairs',
            'amount': '90000', 'notes': '',
            'photo': SimpleUploadedFile('receipt.jpg', b'fake-jpeg',
                                        content_type='image/jpeg')})
        self.assertEqual(r.status_code, 302, r.content[:800])
        exp = OperationalExpense.objects.get(description='MD repairs')
        self.assertEqual(exp.status, 'approved')
        self.assertTrue(exp.attachment_id)
        r = self.clients['md'].get(reverse('pricing:expenses'))
        self.assertContains(r, 'MD fuel')
        self.assertContains(r, 'MD expense')
        self.assertContains(r, 'Complete')
        self.assertNotContains(r, 'GM fuel')
        # Decisions page has no expense queue for anyone.
        r = self.clients['md'].get(reverse('decisions_home'))
        self.assertNotContains(r, 'expense_approve')
        r = self.clients['gm'].get(reverse('decisions_home'))
        self.assertNotContains(r, 'MD fuel')

    def test_view_as_md_only_read_only_audited(self):
        u = self.users
        ProductionHolding.objects.create(officer=u['prod'], material='maize', bags=7)
        r = self.clients['md'].get(
            reverse('operations:view_as', args=[u['prod'].pk]))
        self.assertContains(r, 'read only')
        self.assertContains(r, 'Clean Maize')
        self.assertTrue(AuditLog.objects.filter(action='VIEW_AS').exists())
        for who in ('gm', 'prod', 'raw'):
            r = self.clients[who].get(
                reverse('operations:view_as', args=[u['prod'].pk]))
            self.assertEqual(r.status_code, 403, who)
        # staff list carries the entry point
        r = self.clients['md'].get(reverse('accounts:staff_list'))
        self.assertContains(r, 'View dashboard')

    def test_correction_flow_old_and_new(self):
        u = self.users
        ProductionHolding.objects.create(officer=u['prod'], material='maize', bags=5)
        self.clients['prod'].post(reverse('operations:milling'), {
            'request_key': key(), 'date': self.today, 'material': 'maize',
            'shift': 'morning', 'bags': '5', 'input_weight_kg': '',
            'powder_kg': '415', 'powder_bags': '', 'machine': ''})
        rec = MillingRecord.objects.get()
        r = self.clients['prod'].post(reverse('operations:corrections'), {
            'resource': 'milling-records', 'record_id': rec.pk,
            'requested_change': 'Bags were wrong', 'reason': 'typo',
            'field': 'bags', 'value': '4'})
        self.assertEqual(r.status_code, 302, r.content[:800])
        c = RecordCorrection.objects.get()
        # requester cannot approve own request
        r = self.clients['prod'].post(
            reverse('operations:correction_detail', args=[c.pk]),
            {'action': 'approve', 'note': ''})
        c.refresh_from_db()
        self.assertEqual(c.status, 'pending')
        r = self.clients['md'].post(
            reverse('operations:correction_detail', args=[c.pk]),
            {'action': 'approve', 'note': 'ok'})
        c.refresh_from_db()
        self.assertEqual(c.status, 'approved')
        r = self.clients['prod'].post(
            reverse('operations:correction_detail', args=[c.pk]),
            {'action': 'apply', 'field': 'bags', 'value': '4'})
        c.refresh_from_db()
        rec.refresh_from_db()
        self.assertEqual(c.status, 'applied')
        self.assertEqual(rec.bags, 4)
        self.assertEqual(str(c.new_values.get('bags')), '4')
        r = self.clients['prod'].get(
            reverse('operations:correction_detail', args=[c.pk]))
        self.assertContains(r, 'EDITED')
        self.assertContains(r, '4')
