"""Website brand rebuild: same Noor-Am design as the native app.

Menu navigation only (side menu desktop, drawer mobile — never a bottom
nav), real app logo, gold greeting, every template compiles, and every
no-argument website route renders without a server error for each role.
"""
import pathlib

from django.conf import settings
from django.template import engines
from django.test import Client, TestCase
from django.urls import get_resolver, reverse

from accounts.models import User

ROLES = [
    ('raw', 'store_officer', 'raw'),
    ('prod', 'production_officer', None),
    ('store', 'store_officer', 'finished'),
    ('sales', 'sales_manager', None),
    ('gm', 'manager', None),
    ('md', 'md', None),
]


class BrandClientMixin:
    def setUp(self):
        self.clients = {}
        for name, role, store in ROLES:
            u = User(username='brand_' + name, full_name='Test ' + name,
                     role=role, store_type=store, status='active')
            u.set_password('fictional-test-only-983!')
            u.save()
            c = Client()
            r = c.post(reverse('login'), {'username': u.username,
                       'password': 'fictional-test-only-983!'})
            self.assertEqual(r.status_code, 302, name)
            self.clients[name] = c

class WebsiteBrandTests(BrandClientMixin, TestCase):
    def test_every_template_compiles(self):
        engine = engines['django']
        root = pathlib.Path(settings.BASE_DIR) / 'templates'
        templates = sorted(root.rglob('*.html'))
        self.assertGreaterEqual(len(templates), 120)
        for path in templates:
            engine.get_template(str(path.relative_to(root)))

    def test_login_and_home_carry_app_brand(self):
        r = Client().get(reverse('login'))
        self.assertContains(r, 'img/noor-logo.png')
        self.assertContains(r, 'Noor-Am Foods')
        self.assertContains(r, 'every naira accounted for')
        for name, client in self.clients.items():
            r = client.get(reverse('dashboard'), follow=True)
            self.assertEqual(r.status_code, 200, name)
            self.assertContains(r, 'img/noor-logo.png')
            self.assertContains(r, 'Good ')          # gold greeting
            self.assertContains(r, 'Test ' + name)   # staff name
            self.assertContains(r, 'id="sidebar"')   # menu navigation
            self.assertContains(r, 'menu-toggle')    # mobile drawer menu
            self.assertNotContains(r, 'bottom-nav')
            self.assertNotContains(r, 'bottom_nav')

    def test_gm_sees_no_expenses_anywhere(self):
        r = self.clients['gm'].get(reverse('dashboard'), follow=True)
        self.assertNotContains(r, reverse('pricing:expenses'))
        self.assertEqual(
            self.clients['gm'].get(reverse('pricing:expenses')).status_code,
            403)
        self.assertEqual(
            self.clients['md'].get(reverse('pricing:expenses')).status_code,
            200)

    def test_no_website_route_server_errors_for_any_role(self):
        def walk(patterns, namespace=''):
            for p in patterns:
                if hasattr(p, 'url_patterns'):
                    ns = namespace + (p.namespace + ':' if p.namespace else '')
                    yield from walk(p.url_patterns, ns)
                elif p.name and not p.pattern.converters:
                    yield namespace + p.name

        names = sorted(set(walk(get_resolver().url_patterns)))
        checked = 0
        for name in names:
            if name.startswith(('admin:', 'api')) or 'api' in name.split(':'):
                continue
            try:
                url = reverse(name)
            except Exception:
                continue
            if url.startswith('/api/'):
                continue
            for role, client in self.clients.items():
                r = client.get(url)
                self.assertLess(
                    r.status_code, 500,
                    f'{name} ({url}) as {role} -> {r.status_code}')
                checked += 1
        self.assertGreater(checked, 200)


class WebsiteParityPageTests(BrandClientMixin, TestCase):
    def test_missing_app_pages_now_on_website(self):
        md, gm, raw = (self.clients['md'], self.clients['gm'],
                       self.clients['raw'])
        for name in ('operations:financial_performance',
                     'operations:records_history', 'operations:labour',
                     'operations:control'):
            self.assertEqual(md.get(reverse(name)).status_code, 200, name)
            self.assertEqual(gm.get(reverse(name)).status_code, 403, name)
        for name in ('operations:warehouse_accounts',
                     'operations:warehouse_record_result'):
            self.assertEqual(md.get(reverse(name)).status_code, 200, name)
            self.assertEqual(gm.get(reverse(name)).status_code, 200, name)
            self.assertEqual(raw.get(reverse(name)).status_code, 403, name)
        for client in self.clients.values():
            r = client.get(reverse('operations:notifications'))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, 'Unread')
        r = md.get(reverse('operations:records_history') + '?format=csv')
        self.assertEqual(r.status_code, 200)
        self.assertIn('text/csv', r['Content-Type'])
        r = md.get(reverse('operations:control'))
        self.assertContains(r, 'Factory reset')
