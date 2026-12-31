"""Website audit 2026-12-31: no raw code in rendered pages, balances
from the same aggregates as the app API, Sarah's latest corrections
(owed breakdown, FP split + chart colours, labour without payments,
shortage record not settle, receipts not vertical)."""
import re
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import get_resolver, reverse
from django.utils import timezone

from accounts.models import User

ROLES = [('raw', 'store_officer', 'raw'),
         ('prod', 'production_officer', None),
         ('store', 'store_officer', 'finished'),
         ('sales', 'sales_manager', None),
         ('gm', 'manager', None), ('md', 'md', None)]

RAW_PATTERNS = [
    r'\{%', r'\{\{', r"<class '", r'Decimal\(', r'datetime\.',
    r'<QuerySet', r'object at 0x', r"\{'[a-z_]+':", r'\["[a-z_]+",',
    r'&lt;class', r'None</', r'>None<', r'\bNone\b(?=</)',
]


def strip_code(html):
    html = re.sub(r'<script.*?</script>', '', html, flags=re.S)
    html = re.sub(r'<style.*?</style>', '', html, flags=re.S)
    return html


class WebsiteAuditTests(TestCase):
    def setUp(self):
        self.users, self.clients = {}, {}
        for name, role, store in ROLES:
            u = User(username='audit_' + name, full_name='Test ' + name,
                     role=role, store_type=store, status='active')
            u.set_password('fictional-test-only-983!')
            u.save()
            c = Client()
            r = c.post(reverse('login'), {'username': u.username,
                       'password': 'fictional-test-only-983!'})
            self.assertEqual(r.status_code, 302, name)
            self.users[name], self.clients[name] = u, c
        self.today = timezone.localdate()
        self._seed()

    def _seed(self):
        u, today = self.users, self.today
        from bag_stock.models import (CleaningJob, FinishedHandover,
                                      FinishedProductionStock,
                                      FinishedStoreCount, FinishedStoreStock,
                                      MillingRecord, PackagingRecord,
                                      PowderHolding, ProductionHolding,
                                      ProductionTransfer, SalesGoodsHandover,
                                      SalesManagerStock)
        from commerce.models import (MoneyCorrectionRequest, MoneyHandover,
                                     MoneyHandoverReceipt, ReportedSale)
        from finished_store.models import (FinishedGoodsIssuance,
                                           FinishedGoodsReceipt, Warehouse,
                                           WarehouseDelivery)
        from pricing.models import OperationalExpense, PriceConfig
        from procurement.models import RawMaterialIssuance, RawMaterialReceipt
        from production.models import BrandSale, BranReceipt
        from sales.models import (DirectSalePayment, GMRemittance,
                                  SalesManagerCollection,
                                  SalesManagerPayment, SalesPerson,
                                  SalesRecord, SalesResult)
        from api_v1.models import BranCollection, Notification, RecordCorrection

        ProductionHolding.objects.create(officer=u['prod'], material='maize', bags=7)
        ProductionHolding.objects.create(officer=u['prod'], material='wheat', bags=3)
        PowderHolding.objects.create(officer=u['prod'], material='maize', kg=415)
        FinishedProductionStock.objects.create(officer=u['prod'], material='maize', pack_size_kg=10, packs=9)
        FinishedStoreStock.objects.create(material='maize', pack_size_kg=10, packs=20)
        FinishedStoreStock.objects.create(material='wheat', pack_size_kg=10, packs=11)
        SalesManagerStock.objects.create(officer=u['sales'], material='maize', pack_size_kg=10, packs=12)
        SalesManagerStock.objects.create(officer=u['gm'], material='wheat', pack_size_kg=10, packs=4)
        BranReceipt.objects.create(date=today, material_type='maize', qty_sacks=20, received_by=u['raw'])
        BrandSale.objects.create(date=today, material_type='maize', qty_sacks=2,
                                 buyer_name='Bran Buyer', price_per_sack=1000,
                                 total_amount=2000, amount_cash=1500,
                                 payment_method='cash', recorded_by=u['gm'])
        RawMaterialReceipt.objects.create(date=today, material_type='maize',
                                          supplier='Supplier', num_bags=50,
                                          received_by=u['raw'])
        RawMaterialIssuance.objects.create(date=today, material_type='maize',
                                           num_bags_issued=10,
                                           issued_to='Cleaner', issued_by=u['raw'])
        CleaningJob.objects.create(date=today, material='maize', cleaner='Cleaner',
                                   issued_bags=10, issued_by=u['raw'],
                                   status='shortage_waiting_md', shortage_qty=1,
                                   shortage_reason='One bag short')
        ProductionTransfer.objects.create(date=today, material='maize', bags=5,
                                          sent_by=u['raw'], recipient=u['prod'],
                                          status='shortage_waiting_md',
                                          shortage_qty=1,
                                          shortage_reason='One bag short')
        MillingRecord.objects.create(date=today, material='maize', shift='morning',
                                     bags=5, powder_kg=415, officer=u['prod'])
        PackagingRecord.objects.create(date=today, material='maize', shift='morning',
                                       packs=8, pack_size_kg=10, officer=u['prod'])
        FinishedHandover.objects.create(date=today, material='maize', pack_size_kg=10,
                                        packs=8, sent_by=u['prod'],
                                        recipient=u['store'],
                                        status='shortage_waiting_md',
                                        shortage_qty=1,
                                        shortage_reason='One pack short')
        FinishedStoreCount.objects.create(material='maize', pack_size_kg=10,
                                          counted_packs=20, counted_at=timezone.now(),
                                          scope='finished_store', recorded_by=u['store'])
        SalesGoodsHandover.objects.create(date=today, material='maize', pack_size_kg=10,
                                          packs=6, sent_by=u['store'],
                                          recipient=u['sales'],
                                          status='shortage_waiting_md',
                                          shortage_qty=1,
                                          shortage_reason='One pack short')
        ReportedSale.objects.create(date=today, material='maize', pack_size_kg=10,
                                    packs=4, unit_price=Decimal('9000'),
                                    total=Decimal('36000'), recorded_by=u['sales'],
                                    buyer='Customer',
                                    amount_paid=Decimal('20000'),
                                    commission_amount=Decimal('1800'),
                                    expected_company_amount=Decimal('34200'))
        mh = MoneyHandover.objects.create(date=today, sender=u['sales'],
                                          recipient=u['gm'], route='sales_to_gm',
                                          method='cash', amount=Decimal('10000'))
        receipt = MoneyHandoverReceipt.objects.create(
            handover=mh, amount=Decimal('10000'), actor=u['gm'])
        MoneyCorrectionRequest.objects.create(handover=mh, receipt=receipt,
                                              reason='Wrong amount',
                                              requested_by=u['sales'])
        DirectSalePayment.objects.create(date=today, material_type='wheat', qty_sold=3,
                                         unit_price=Decimal('9000'),
                                         total_sale_value=Decimal('27000'),
                                         amount_received_cash=Decimal('10000'),
                                         balance=Decimal('17000'),
                                         recorded_by=u['gm'], buyer_name='Gate Customer',
                                         status='completed')
        sp = SalesPerson.objects.create(name='Promoter One', channel='promoter',
                                        created_by=u['sales'])
        SalesResult.objects.create(date=today, sales_person=sp, material_type='maize',
                                   qty_sold=2, recorded_by=u['sales'],
                                   gross_value=Decimal('18000'),
                                   commission_amount=Decimal('900'))
        SalesRecord.objects.create(date=today, channel='sales_manager',
                                   unit_price=Decimal('9000'),
                                   total_value=Decimal('18000'), qty_sold=2,
                                   material_type='maize', recorded_by=u['sales'])
        SalesManagerCollection.objects.create(date=today, material_type='maize',
                                              qty_sacks=6, store_officer=u['store'],
                                              sales_manager=u['sales'],
                                              status='accepted',
                                              total_value=Decimal('54000'))
        SalesManagerPayment.objects.create(date=today, sales_manager=u['sales'],
                                           recorded_by=u['sales'],
                                           amount_cash=Decimal('5000'),
                                           status='pending')
        GMRemittance.objects.create(date=today, recorded_by=u['gm'],
                                    amount_cash=Decimal('7000'), status='pending')
        wh = Warehouse.objects.create(name='Warehouse One')
        WarehouseDelivery.objects.create(warehouse=wh, warehouse_name='Warehouse One', delivery_name='Delivery One',
                                         supply_to='Warehouse One',
                                         supply_to_phone='0800', state='Kano', driver_name='Driver', driver_phone='0801', quantity=10, unit_price=Decimal('8000'),
                                         date=today, recorded_by=u['store'],
                                         material_type='maize', status='accepted')
        FinishedGoodsReceipt.objects.create(date=today, product_size='10kg',
                                            qty_received=20, material_type='maize',
                                            status='accepted')
        FinishedGoodsIssuance.objects.create(date=today, product_size='10kg',
                                             qty_issued=6, channel='sales_manager',
                                             issued_by=u['store'],
                                             material_type='maize', status='accepted')
        PriceConfig.objects.create(channel='sales_manager', product_size='10kg',
                                   price_per_unit=Decimal('9000'),
                                   effective_from=today, created_by=u['md'])
        OperationalExpense.objects.create(date=today, description='Fuel',
                                          amount=Decimal('3000'),
                                          recorded_by=u['md'], status='approved')
        BranCollection.objects.create(material='maize', customer_name='Bran Buyer',
                                      bags=2, recorded_by_id=u['raw'].pk,
                                      status='pending_gm')
        RecordCorrection.objects.create(requested_by_id=u['prod'].pk,
                                        resource='milling-records', record_id=1,
                                        requested_change='Bags were wrong')
        Notification.objects.create(user_id=u['md'].pk, title='Shortage waiting',
                                    body='A shortage is waiting for the MD.',
                                    kind='shortage_waiting_md')

    def _routes(self):
        def walk(patterns, namespace=''):
            for p in patterns:
                if hasattr(p, 'url_patterns'):
                    ns = namespace + (p.namespace + ':' if p.namespace else '')
                    yield from walk(p.url_patterns, ns)
                elif p.name:
                    yield namespace + p.name, list(p.pattern.converters)
        seen = {}
        for name, convs in walk(get_resolver().url_patterns):
            if name.startswith('admin:') or 'api' in name.split(':'):
                continue
            seen.setdefault(name, convs)
        return seen

    def test_crawl_no_raw_code(self):
        routes = self._routes()
        leaks, errors, checked, ok200 = [], [], 0, 0
        for name, convs in sorted(routes.items()):
            args = []
            for c in convs:
                args.append(1 if c == 'int' or True else 'x')
            # str converters need a string; int converters accept 1
            try:
                url = reverse(name, args=args) if args else reverse(name)
            except Exception:
                # warehouse key / receipt code style routes
                try:
                    url = reverse(name, args=['warehouse-one'] * len(args))
                except Exception as e:
                    errors.append(f'{name}: reverse {e}')
                    continue
            if url.startswith('/api/') or name == 'health':
                continue  # API JSON, not a website page
            for role, client in self.clients.items():
                r = client.get(url)
                checked += 1
                if r.status_code >= 500:
                    errors.append(f'{name} {url} as {role} -> {r.status_code}')
                    continue
                if r.status_code != 200:
                    continue
                ok200 += 1
                html = strip_code(r.content.decode('utf-8', 'replace'))
                text = re.sub(r'<[^>]+>', ' ', html)
                for m in re.finditer(r'\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|\b[a-z]+-[a-z]+(?:-[a-z]+)+\b', text):
                    if m.group(0).startswith('audit_'):
                        continue  # seeded usernames are real usernames
                    if 'logged in' in text[m.start():m.start()+30]:
                        continue  # audit description naming the user
                    if '(raw_store)' in text[max(0,m.start()-30):m.start()+30]:
                        continue  # audit description from api custody
                    leaks.append(f'{name} {url} as {role}: CODE {m.group(0)!r} ...{text[max(0,m.start()-50):m.start()+70]!r}')
                for pat in RAW_PATTERNS:
                    for m in re.finditer(pat, html):
                        leaks.append(f'{name} {url} as {role}: {pat!r} ...'
                                     f'{html[max(0,m.start()-60):m.start()+80]!r}')
                        break
        print(f'\nROUTES {len(routes)} checked {checked} ok200 {ok200}')
        print('ERRORS', len(errors))
        for e in errors[:40]:
            print(' ', e)
        print('LEAKS', len(leaks))
        for leak in leaks[:80]:
            print(' ', leak)
        self.assertEqual(errors, [])
        self.assertEqual(leaks, [])


    def test_owed_breakdown_matches_api_aggregates(self):
        from api_v1.aggregates import owed_to_company
        from operations.website_balances import owed_breakdown
        owed, api = owed_breakdown(), owed_to_company()
        self.assertEqual(str(owed['sales_managers']),
                         str(Decimal(api['with_sales_managers'])))
        # GM component = direct held/unpaid + SM money confirmed
        # to GM - sent to MD (not direct_owing alone).
        self.assertEqual(str(owed['general_manager']),
                         str(Decimal(api['components']
                                     ['general_manager'])))
        self.assertEqual(str(owed['warehouses']),
                         str(Decimal(api['components']
                                     ['warehouses'])))
        self.assertEqual(str(owed['total']),
                         str(Decimal(api['owed_total'])))
        self.assertEqual(owed['total'], owed['sales_managers']
                         + owed['warehouses'] + owed['general_manager'])
        for name in ('reports:dashboard', 'reports:outstanding',
                     'reports:sales', 'reports:oversight',
                     'reconciliation:dashboard'):
            r = self.clients['md'].get(reverse(name))
            self.assertEqual(r.status_code, 200, name)
            for label in ('Sales Managers', 'Warehouses',
                          'General Manager', 'Total owed'):
                self.assertContains(r, label, msg_prefix=name)

    def test_financial_performance_split_and_chart_colours(self):
        r = self.clients['md'].get(
            reverse('operations:financial_performance'))
        self.assertEqual(r.status_code, 200)
        for label in ('Expenses, commission and bonus — separate',
                      'Commission', 'Bonus',
                      'Money still owed — who owes it'):
            self.assertContains(r, label)
        # Sarah's chart colours: SM yellow, bran red, warehouse deep blue
        for colour in ('#E8B400', '#C0392B', '#0B3D91'):
            self.assertContains(r, colour)
        r = self.clients['md'].get(
            reverse('operations:financial_performance') + '?month=all')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Commission')

    def test_labour_no_payment_paid_remaining(self):
        r = self.clients['md'].get(reverse('operations:labour'))
        self.assertEqual(r.status_code, 200)
        for gone in ('Record labour payment', 'Paid to labourers',
                     'Remaining', 'Labour payments'):
            self.assertNotContains(r, gone)
        r = self.clients['md'].post(reverse('operations:labour'),
                                    {'action': 'payment', 'amount': '100'})
        self.assertEqual(r.status_code, 302)
        from api_v1.models import LabourPayment
        self.assertFalse(LabourPayment.objects.exists())

    def test_shortage_record_not_settle(self):
        # Finished handover seeded shortage_waiting_md
        r = self.clients['md'].get(
            reverse('operations:finished_detail', args=[1]))
        self.assertContains(r, 'Shortage record')
        self.assertContains(r, 'Shortage: waiting for MD')
        self.assertContains(r, 'OK, close')
        self.assertContains(r, 'Send back for correction')
        self.assertNotContains(r, '>Settle<')
        # MD closes it through the website
        r = self.clients['md'].post(
            reverse('operations:finished_detail', args=[1]),
            {'action': 'shortage_decision', 'decision': 'close',
             'note': ''})
        self.assertEqual(r.status_code, 302)
        from bag_stock.models import FinishedHandover
        self.assertEqual(FinishedHandover.objects.get(pk=1).status,
                         'closed_with_shortage')
        # Cleaning + sales-goods + production shortage records show too
        for name in ('operations:cleaning_detail',
                     'operations:sales_goods_detail',
                     'operations:production_decide'):
            r = self.clients['md'].get(reverse(name, args=[1]))
            self.assertContains(r, 'Shortage record', msg_prefix=name)

    def test_receipt_not_vertical(self):
        r = self.clients['sales'].get(reverse('sales:receipt', args=[1]))
        if r.status_code != 200:
            r = self.clients['md'].get(reverse('sales:receipt', args=[1]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'receipt-sheet')
        self.assertContains(r, 'receipt-grid')
        self.assertContains(r, 'receipt-lines')
