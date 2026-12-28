"""Pass 3 contract gaps: native-called paths + PDF export.

Covers the alias endpoints added to the registry (bran-collections,
notifications/remind, role-counts, role-history, staff/roles), the
template paths' canonical equivalents, and format=pdf on the MD
report export. Aliases must keep canonical roles (fail-closed):
production never sees bran, role writes stay MD-only, remind notifies
only the one responsible person.
"""
import base64
import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from api_v1.models import BranCollection, ExportJob, Notification
from api_v1.registry import ENDPOINTS
from .test_stage2_server import make_user, PW


class Pass3ContractTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1")}

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(path, data=json.dumps(body or {}),
                                content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def bran(self, hours_old=0, status="pending_gm"):
        c = BranCollection.objects.create(
            material="maize", customer_name="Buyer", bags=3,
            recorded_by_id=self.raw.pk, status=status)
        if hours_old:
            BranCollection.objects.filter(pk=c.pk).update(
                created_at=timezone.now() - timedelta(hours=hours_old))
        return c

    # -- registry / template canonical equivalents ----------------------
    def test_registry_rows_and_template_equivalents(self):
        rows = {(e["method"], e["path"]): e for e in ENDPOINTS}
        # dashboards/{role}/ expands to exactly these six.
        for slug in ("raw-store", "production", "finished-store",
                     "sales-manager", "general-manager", "md"):
            self.assertIn(("GET", f"/api/v1/dashboards/{slug}/"), rows)
        # {resource}/{id}/confirm-return/ for every handover resource.
        for res in ("production-handovers", "finished-handovers",
                    "sales-handovers", "direct-sales-issues",
                    "money-handovers"):
            self.assertIn(("POST", f"/api/v1/{res}/{{id}}/confirm-return/"),
                          rows)
        # role-changes/{id}/{action}/ canonical actions.
        for action in ("count", "approve", "recount", "reject"):
            self.assertIn(
                ("POST", f"/api/v1/role-changes/{{id}}/{action}/"), rows)
        # New pass-3 rows with canonical roles.
        self.assertEqual(
            rows[("GET", "/api/v1/bran-collections/")]["roles"],
            ["raw_store", "gm", "md"])
        self.assertEqual(
            rows[("POST", "/api/v1/role-counts/{id}/approve/")]["roles"],
            ["md"])
        self.assertEqual(
            rows[("GET", "/api/v1/staff/roles/")]["roles"], ["gm", "md"])
        self.assertIn(("POST", "/api/v1/notifications/remind/"), rows)
        # Nothing forbidden was added.
        paths = [e["path"] for e in ENDPOINTS]
        self.assertFalse([p for p in paths if "bank" in p])
        self.assertFalse([p for p in paths if "warehouse-sale" in p])

    # -- bran-collections alias ------------------------------------------
    def test_bran_collections_alias_roles(self):
        c = self.bran()
        r = self.get("raw1", "/api/v1/bran-collections/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([x["id"] for x in r.json()["data"]], [c.pk])
        self.assertEqual(self.get("gm1", "/api/v1/bran-collections/")
                         .status_code, 200)
        self.assertEqual(self.get("md1", "/api/v1/bran-collections/")
                         .status_code, 200)
        # Production is never a bran role; finished store neither.
        self.assertEqual(self.get("prod1", "/api/v1/bran-collections/")
                         .status_code, 403)
        self.assertEqual(self.get("fin1", "/api/v1/bran-collections/")
                         .status_code, 403)
        r = self.get("raw1", f"/api/v1/bran-collections/{c.pk}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(
            self.get("prod1", f"/api/v1/bran-collections/{c.pk}/")
            .status_code, 403)

    # -- role fallback aliases -------------------------------------------
    def test_role_fallback_aliases(self):
        r = self.get("md1", "/api/v1/staff/roles/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(len(r.json()["data"]), 6)
        self.assertEqual(self.get("gm1", "/api/v1/staff/roles/")
                         .status_code, 200)
        self.assertEqual(self.get("raw1", "/api/v1/staff/roles/")
                         .status_code, 403)
        self.assertEqual(self.get("md1", "/api/v1/role-history/")
                         .status_code, 200)
        self.assertEqual(self.get("raw1", "/api/v1/role-history/")
                         .status_code, 403)
        r = self.get("md1", "/api/v1/role-counts/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsInstance(r.json()["data"], list)
        # Approve/recount stay MD-only writes; unknown id is a 404.
        self.assertEqual(
            self.post("gm1", "/api/v1/role-counts/999/approve/")
            .status_code, 403)
        self.assertEqual(
            self.post("md1", "/api/v1/role-counts/999/approve/")
            .status_code, 404)
        self.assertEqual(
            self.post("md1", "/api/v1/role-counts/999/recount/")
            .status_code, 404)

    # -- notifications/remind ---------------------------------------------
    def test_remind_notifies_responsible_person_only(self):
        c = self.bran(hours_old=49)
        r = self.post("raw1", "/api/v1/notifications/remind/", {
            "record_id": c.pk, "resource": "bran-collections",
            "reason": "Waiting over 48 hours"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["responsible_user_id"], self.gm.pk)
        notes = Notification.objects.filter(kind="ageing_reminder")
        self.assertEqual([n.user_id for n in notes], [self.gm.pk])
        self.assertEqual(notes[0].payload["resource"], "bran-collections")
        self.assertEqual(notes[0].payload["record_id"], c.pk)
        # Repeat tap same day dedupes: still exactly one row.
        r = self.post("raw1", "/api/v1/notifications/remind/", {
            "record_id": c.pk, "resource": "bran/collections"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(
            Notification.objects.filter(kind="ageing_reminder").count(), 1)

    def test_remind_fail_closed(self):
        young = self.bran(hours_old=1)
        decided = self.bran(hours_old=72, status="confirmed")
        aged = self.bran(hours_old=72)
        cases = [
            # Not yet 48h old.
            ("raw1", {"record_id": young.pk,
                      "resource": "bran-collections"}, 409),
            # Already decided.
            ("raw1", {"record_id": decided.pk,
                      "resource": "bran-collections"}, 409),
            # Unknown resource / missing record id.
            ("raw1", {"record_id": aged.pk, "resource": "nope"}, 422),
            ("raw1", {"resource": "bran-collections"}, 422),
            ("raw1", {"record_id": 99999,
                      "resource": "bran-collections"}, 404),
            # Unrelated caller cannot remind.
            ("prod1", {"record_id": aged.pk,
                       "resource": "bran-collections"}, 403),
            # The responsible person (GM) cannot remind themselves.
            ("gm1", {"record_id": aged.pk,
                     "resource": "bran-collections"}, 403),
        ]
        for who, body, want in cases:
            r = self.post(who, "/api/v1/notifications/remind/", body)
            self.assertEqual(r.status_code, want, (who, body, r.content))
        self.assertEqual(
            Notification.objects.filter(kind="ageing_reminder").count(), 0)

    # -- export format=pdf --------------------------------------------------
    def test_export_pdf_alongside_csv(self):
        # Seed a real sale so the sales export has a reported_sale row.
        from pricing.models import PriceConfig
        PriceConfig.objects.get_or_create(
            channel="sales_manager", material_type="maize",
            product_size="10kg", effective_from="2020-01-01",
            defaults={"price_per_unit": "5000", "created_by": self.md})
        from bag_stock.models import SalesManagerStock
        SalesManagerStock.objects.update_or_create(
            officer=self.sm, material="maize", pack_size_kg=10,
            defaults={"packs": 100})
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "pack_size_kg": "10", "packs": 2,
                       "unit_price": "5000", "total": "10000",
                       "buyer": "Buyer B"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("md1", "/api/v1/exports/",
                      {"report": "sales", "format": "pdf"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["format"], "pdf")
        pdf = base64.b64decode(data["pdf_base64"])
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"%%EOF", pdf)
        job = ExportJob.objects.get(pk=data["id"])
        self.assertEqual(job.fmt, "pdf")
        dl = self.get("md1", f"/api/v1/exports/{job.pk}/download/")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl["Content-Type"], "application/pdf")
        self.assertTrue(dl.content.startswith(b"%PDF-1.4"))
        # CSV contract unchanged; bad format and non-MD refused.
        r = self.post("md1", "/api/v1/exports/",
                      {"report": "sales", "format": "csv"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("reported_sale", r.json()["data"]["csv"])
        self.assertEqual(self.post("md1", "/api/v1/exports/",
                                   {"report": "sales",
                                    "format": "xlsx"}).status_code, 422)
        self.assertEqual(self.post("gm1", "/api/v1/exports/",
                                   {"report": "sales",
                                    "format": "pdf"}).status_code, 403)
