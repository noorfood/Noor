import hashlib, pathlib
from django.conf import settings
from django.contrib import admin
from django.core.management import get_commands
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from accounts.models import User

ROOT = pathlib.Path(settings.BASE_DIR)

class Phase1SafetyTests(TestCase):
    def test_plain_password_field_absent(self):
        self.assertNotIn('plain_password', [f.name for f in User._meta.fields])
    @override_settings(NOOR_ALLOW_LEGACY_SHA256=False)
    def test_legacy_sha256_rejected_by_default(self):
        u = User(username='legacy', full_name='Legacy', role='manager', status='active',
                 password_hash=hashlib.sha256(b'old-test-password').hexdigest())
        self.assertFalse(u.check_password('old-test-password'))
    def test_god_mode_and_wipe_absent(self):
        self.assertEqual(self.client.get('/data-explorer/').status_code, 404)
        self.assertNotIn('wipe_system_data', get_commands())
        self.assertNotIn('seed_users', get_commands())
        self.assertFalse((ROOT/'data_explorer').exists())
    def test_build_has_no_migrate(self):
        self.assertNotIn('manage.py migrate', (ROOT/'build.sh').read_text())
    def test_package_hygiene_paths_absent(self):
        for p in ['.env','noor_foods.db','staticfiles','finance_rehearsal']:
            self.assertFalse((ROOT/p).exists(), p)
    def test_admin_default_deny(self):
        for model, model_admin in admin.site._registry.items():
            self.assertFalse(model_admin.has_add_permission(None), model)
            self.assertFalse(model_admin.has_change_permission(None), model)
            self.assertFalse(model_admin.has_delete_permission(None), model)
            self.assertEqual(list(getattr(model_admin,'actions',[]) or []), [], model)
    def test_login_throttling(self):
        u=User(username='throttle',full_name='T',role='manager',status='active')
        u.set_password('fictional-password-498!'); u.save()
        for _ in range(5):
            self.client.post(reverse('login'),{'username':'throttle','password':'wrong-password'})
        r=self.client.post(reverse('login'),{'username':'throttle','password':'fictional-password-498!'})
        self.assertContains(r,'Invalid username or password.')
        self.assertFalse(self.client.session.get('user_id'))
    def test_must_change_password_redirect(self):
        u=User(username='mustchange',full_name='M',role='manager',status='active',must_change_password=True)
        u.set_password('fictional-password-498!'); u.save()
        r=self.client.post(reverse('login'),{'username':'mustchange','password':'fictional-password-498!'})
        self.assertRedirects(r, reverse('accounts:change_password'), fetch_redirect_response=False)
