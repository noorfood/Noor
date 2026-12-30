"""Integration fixes 2026-12-29b: changed payloads stay bound."""
import json
from decimal import Decimal

from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
from django.test import TestCase
from django.utils import timezone

from accounts.models import User

PW = "DemoPass123!"


def mkuser(username, role, name=None):
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u = User(username=username, full_name=name or username, role=role,
             status="active")
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class IntegrationFixesTests(TestCase):
    def setUp(self):
        self.md = mkuser("md1", "md", "Md One")
        self.gm = mkuser("gm1", "manager", "Gm One")
        self.sm = mkuser("sm1", "sales_manager", "Sm One")
        self.raw = mkuser("raw1", "raw_store", "Raw One")
        self.hdr = {}
        for name in ("md1", "gm1", "sm1", "raw1"):
            r = self.client.post("/api/v1/auth/login/", data=json.dumps(
                {"username": name, "password": PW,
                 "device_id": f"dev-{name}"}),
                content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content)
            self.hdr[name] = {"HTTP_AUTHORIZATION":
                              f"Bearer {r.json()['data']['access']}"}

    def get(self, who, path):
        r = self.client.get(path, **self.hdr[who])
        self.assertEqual(r.status_code, 200, (path, r.content))
        return r.json()["data"]

    def test_app_config_and_help(self):
        data = self.get("md1", "/api/v1/app/config/")
        fig = data.get("figures") or data
        self.assertEqual(fig["version"], "1.2.0")
        self.assertEqual(fig["business_name"], "Noor-Am")
        self.assertIsNone(fig["business_address"])
        help_data = self.get("md1", "/api/v1/content/help/")
        topics = (help_data.get("figures") or help_data).get("topics") \
            or help_data.get("topics") or []
        self.assertGreaterEqual(len(topics), 8)

    def test_expense_category_paid_to_tender_attachment_stored(self):
        r = self.client.post("/api/v1/expenses/", data=json.dumps(
            {"category": "Fuel", "description": "Fuel", "amount": "5000",
             "paid_to": "Petrol station", "tender": "bank",
             "date": str(timezone.localdate())}),
            content_type="application/json", **self.hdr["md1"])  # MD records expenses (2026-12-30)
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["category"], "Fuel")
        self.assertEqual(data["paid_to"], "Petrol station")
        self.assertEqual(data["tender"], "bank")
        self.assertEqual(data["record_type"], "expenses")

    def test_bran_unknown_then_gm_total_confirm(self):
        from api_v1.models import BranCollection, OpeningBalance
        OpeningBalance.objects.create(
            staff_id=self.raw.pk, balance_type="bran_bags",
            material="maize", quantity=20, delta=20,
            entered_by_id=self.md.pk)
        c = BranCollection.objects.create(
            material="maize", customer_name="Bran Buyer", bags=4,
            recorded_by_id=self.raw.pk)
        from api_v1.serializers import serialize
        out = serialize(c)
        self.assertIsNone(out["unit_price"])
        self.assertIsNone(out["total_amount"])
        self.assertIsNone(out["balance"])
        r = self.client.post(
            f"/api/v1/bran/collections/{c.pk}/confirm/",
            data=json.dumps({"amount_paid": "6000",
                             "payment_status": "partial",
                             "payment_method": "cash",
                             "total_amount": "10000"}),
            content_type="application/json", **self.hdr["gm1"])
        self.assertIn(r.status_code, (200, 201), r.content)
        c.refresh_from_db()
        self.assertEqual(c.total_amount, Decimal("10000"))
        self.assertEqual(c.unit_price, Decimal("2500"))
        out = serialize(c)
        self.assertEqual(Decimal(str(out["balance"])), Decimal("4000"))

    def test_customer_balances_since_via_and_detail(self):
        from commerce.models import ReportedSale
        ReportedSale.objects.create(
            date=timezone.localdate(), material="maize",
            pack_size_kg=10, packs=2, unit_price=5000, total=10000,
            buyer="Buyer B", recorded_by=self.sm)
        data = self.get("md1", "/api/v1/customers/balances/")
        fig = data.get("figures") or data
        rows = fig["customers"]
        row = [x for x in rows if x["name"] == "Buyer B"][0]
        self.assertEqual(Decimal(row["outstanding_balance"]),
                         Decimal("10000"))
        self.assertIsNotNone(row["since"])
        self.assertEqual(row["sales_manager_name"], "Sm One")
        self.assertIsNone(row["customer_id"])  # typed buyer, no record

    def test_report_extras_kpi_matches_channels_custom(self):
        from commerce.models import ReportedSale
        ReportedSale.objects.create(
            date=timezone.localdate(), material="maize",
            pack_size_kg=10, packs=2, unit_price=5000, total=10000,
            buyer="Buyer B", recorded_by=self.sm)
        today = str(timezone.localdate())
        data = self.get(
            "md1",
            f"/api/v1/reports/?period=custom&start={today}&end={today}")
        fig = data.get("figures") or data
        self.assertEqual(Decimal(str(fig["sales_total"])),
                         Decimal("10000"))
        ch = fig["sales_by_channel"]
        self.assertEqual(
            Decimal(str(ch["sales_managers"]["amount"])),
            Decimal("10000"))
        self.assertIn("company_flow", fig)
        self.assertIn("money_trail", fig)
        self.assertIn("deliveries", fig)

    def test_money_confirmed_remaining_and_receipt_fields(self):
        from commerce.models import MoneyHandover, MoneyHandoverReceipt
        h = MoneyHandover.objects.create(
            date=timezone.localdate(), sender=self.gm, recipient=self.md,
            route="gm_to_md", method="cash", amount=10000,
            status="pending")
        MoneyHandoverReceipt.objects.create(
            handover=h, amount=4000, actor=self.md)
        from api_v1.serializers import serialize
        out = serialize(h)
        self.assertEqual(Decimal(str(out["confirmed_amount"])),
                         Decimal("4000"))
        self.assertEqual(Decimal(str(out["remaining_amount"])),
                         Decimal("6000"))
        self.assertEqual(out["receiver_name"], "Md One")
        self.assertIsNotNone(out["received_at"])
        self.assertEqual(out["record_type"], "money-handovers")

    def test_cleaning_return_receiver_and_completed(self):
        from bag_stock.models import CleaningJob, CleaningReturn
        job = CleaningJob.objects.create(
            date=timezone.localdate(), material="maize", cleaner="C",
            issued_bags=10, issued_by=self.raw, status="closed")
        CleaningReturn.objects.create(
            job=job, date=timezone.localdate(), clean_bags=10,
            is_final=True, received_by=self.raw)
        from api_v1.serializers import serialize
        out = serialize(job)
        self.assertIsNotNone(out["completed_at"])
        rets = out.get("returns") or []
        if rets:
            self.assertEqual(rets[0]["received_by_name"], "Raw One")

    def test_decisions_queue_and_ledger_and_disputed_filter(self):
        data = self.get("md1", "/api/v1/decisions/")
        fig = data.get("figures") or data
        self.assertIn("total_waiting", fig)
        led = self.get("md1", "/api/v1/ledger/")
        self.assertIn("movements", json.dumps(led))
        r = self.client.get(
            "/api/v1/handovers/?status=disputed,partial",
            **self.hdr["md1"])
        self.assertEqual(r.status_code, 200, r.content)

    def test_raw_cost_pending_filter(self):
        r = self.client.get("/api/v1/raw-receipts/?cost=pending",
                            **self.hdr["md1"])
        self.assertEqual(r.status_code, 200, r.content)

    def test_view_as_needs_action(self):
        data = self.get("md1", f"/api/v1/staff/{self.sm.pk}/view-as/")
        self.assertIn("needs_action", data)

    def test_attachment_metadata_data_url(self):
        from api_v1.models import Attachment
        import base64
        from django.core.files.base import ContentFile
        att = Attachment(filename="proof.png",
                         content_type="image/png",
                         owner_id=self.md.pk)
        att.file.save("proof.png", ContentFile(b"\x89PNG"),
                      save=True)
        r = self.client.get(f"/api/v1/attachments/{att.pk}/",
                            **self.hdr["md1"])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("data:", json.dumps(r.json()))
