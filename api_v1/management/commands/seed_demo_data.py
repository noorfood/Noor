"""Fictional demo data only (brief 10.9). Idempotent. Refuses in production.
Demo password: env NOOR_DEMO_PASSWORD or 'DemoPass123!' — demo only, never live."""
import os
from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from api_v1 import auth as A
from api_v1.models import ApiRecord, Notification

DEMO_USERS = [  # username, full name, accounts role, store_type, api role
    ("demo_md", "Demo Managing Director", "md", None, "md"),
    ("demo_gm", "Demo General Manager", "manager", None, "gm"),
    ("demo_raw", "Demo Raw Store Officer", "store_officer", "raw", "raw_store"),
    ("demo_production", "Demo Production Officer", "production_officer", None, "production"),
    ("demo_finished", "Demo Finished Store Officer", "store_officer", "finished", "finished_store"),
    ("demo_sales", "Demo Sales Manager", "sales_manager", None, "sales_manager"),
]
DEMO_RECORDS = [
    ("customers", "CUS-DEMO-1", {"name": "Demo Customer One", "phone": "08000000001"}),
    ("cleaners", "CLN-DEMO-1", {"name": "Demo Cleaner One", "phone": "08000000002"}),
    ("suppliers", "SUP-DEMO-1", {"name": "Demo Supplier One", "phone": "08000000003"}),
    ("machines", "MAC-DEMO-1", {"name": "Demo Mill 1"}),
    ("products", "PRD-DEMO-1", {"name": "10kg pack", "size": "10kg", "pieces": 10}),
    ("pack-sizes", "PCK-DEMO-1", {"size": "10kg"}),
    ("credit-limits", "CRL-DEMO-1", {"default_limit": "500000.00"}),
]


class Command(BaseCommand):
    help = "Seed fictional demo users/records for API testing."

    def handle(self, *args, **opts):
        if os.environ.get("NOOR_PRODUCTION") or getattr(settings, "NOOR_PRODUCTION", False):
            raise CommandError("Refusing to seed demo data in production.")
        if not (settings.DEBUG or os.environ.get("NOOR_ALLOW_DEMO_SEED") == "1"):
            raise CommandError("Demo seed needs DEBUG or NOOR_ALLOW_DEMO_SEED=1 (never on live).")
        password = os.environ.get("NOOR_DEMO_PASSWORD", "DemoPass123!")
        User = A.user_model()
        fields = {f.name for f in User._meta.concrete_fields}
        for username, full, role, store, api_role in DEMO_USERS:
            u = User.objects.filter(username=username).first()
            if not u:
                kwargs = {"username": username}
                if "full_name" in fields: kwargs["full_name"] = full
                if "first_name" in fields: kwargs["first_name"] = full
                if "role" in fields: kwargs["role"] = role
                if "store_type" in fields: kwargs["store_type"] = store
                u = User(**kwargs); u.set_password(password); u.save()
                if "role" not in fields:  # AUTH_USER fallback: role via group
                    from django.contrib.auth.models import Group
                    g, _ = Group.objects.get_or_create(name=api_role); u.groups.add(g)
            self.stdout.write(f"user {username} ({api_role})")
        for kind, ref, payload in DEMO_RECORDS:
            ApiRecord.objects.get_or_create(kind=kind, reference=ref,
                                            defaults={"payload": payload, "status": "active"})
        md = User.objects.filter(username="demo_md").first()
        if md:
            Notification.objects.get_or_create(user_id=md.pk, title="Demo notification",
                                               defaults={"body": "Fictional demo data.", "kind": "demo"})
        self.stdout.write(self.style.SUCCESS("Demo data seeded (fictional)."))
