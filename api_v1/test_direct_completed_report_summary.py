"""Owner 2026-12-27: GM direct sale Completed on save (no review,
no needs-action, Partial payment separate) + report summary API
(today default, week/month/custom, cards, grouped/filtered/paginated
records, full-period totals)."""
import json
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bag_stock.models import SalesManagerStock
from pricing.models import OperationalExpense, PriceConfig
from procurement.models import RawMaterialReceipt
from sales.models import DirectSalePayment

from .models import Notification
from .notifications import notification_needs_action, unread_count
from .test_handover_workflow import PW, make_user


class DirectCompletedReportSummaryTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.today = timezone.localdate()
        self.tokens = {}
        for name in ("md1", "gm1"):
            r = self.client.post("/api/v1/auth/login/", data=json.dumps(
                {"username": name, "password": PW,
                 "device_id": f"dev-{name}"}),
                content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content)
            self.tokens[name] = r.json()["data"]["access"]
        PriceConfig.objects.create(
            channel="company", material_type="maize", product_size="10kg",
            price_per_unit="9000", effective_from="2026-01-01",
            created_by=self.md)
        SalesManagerStock.objects.create(
            officer_id=self.gm.pk, material="maize", pack_size_kg=10,
            packs=100)

    def call(self, who, method, path, body=None):
        fn = getattr(self.client, method)
        kw = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}
        if body is not None:
            kw.update(data=json.dumps(body),
                      content_type="application/json")
        return fn(path, **kw)

    def test_direct_sale_completed_partial_no_review(self):
        r = self.call("gm1", "post", "/api/v1/direct-sales/", {
            "material_type": "maize", "qty_sold": 2,
            "buyer_name": "Amina", "amount_paid": "10000",
            "payment_method": "cash", "payment_status": "partial",
            "status": "pending_md"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual((d["status"], d["status_label"],
                          d["viewer_status"]),
                         ("completed", "Completed", "completed"))
        self.assertEqual((d["payment_status"],
                          d["payment_status_label"],
                          d["outstanding_balance"]),
                         ("partial", "Partial", "8000.00"))
        sale = DirectSalePayment.objects.get(pk=d["id"])
        self.assertEqual(sale.status, "completed")
        # No review notification to MD, nothing needs action.
        self.assertFalse(Notification.objects.filter(
            kind__in=("direct_sale_waiting_md", "direct_sale_decided"),
            user_id=self.md.pk).exists())
        self.assertEqual(unread_count(self.md.pk), 0)
        # Detail agrees; legacy confirm/reject decide nothing.
        detail = self.call("md1", "get",
                           f"/api/v1/direct-sales/{sale.pk}/").json()["data"]
        self.assertEqual(detail["status_label"], "Completed")
        self.assertEqual(detail["payment_status_label"], "Partial")
        for action in ("confirm", "reject"):
            out = self.call("md1", "post",
                            f"/api/v1/direct-sales/{sale.pk}/{action}/",
                            {}).json()["data"]
            self.assertEqual(out["status"], "completed")
        sale.refresh_from_db()
        self.assertEqual(sale.status, "completed")
        # Legacy waiting notification never needs action / counts.
        n = Notification.objects.create(
            user_id=self.md.pk, title="old", kind="direct_sale_waiting_md",
            reference=f"api:direct-sales:{sale.pk}",
            payload={"resource": "direct-sales", "record_id": sale.pk})
        self.assertFalse(notification_needs_action(n))
        self.assertEqual(unread_count(self.md.pk), 0)
        # Follow-up clearing the balance: still Completed, payment Full.
        r = self.call("gm1", "post",
                      f"/api/v1/direct-sales/{sale.pk}/payments/",
                      {"amount": "8000", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        detail = self.call("md1", "get",
                           f"/api/v1/direct-sales/{sale.pk}/").json()["data"]
        self.assertEqual((detail["status"], detail["payment_status"],
                          detail["outstanding_balance"]),
                         ("completed", "full", "0.00"))

    def _seed_report(self):
        t = self.today
        for i in range(25):
            RawMaterialReceipt.objects.create(
                date=t, material_type="maize", supplier=f"Supplier {i}",
                num_bags=2, received_by=self.raw)
        RawMaterialReceipt.objects.create(
            date=t - timedelta(days=40), material_type="wheat",
            supplier="Old Wheat", num_bags=7, received_by=self.raw)
        OperationalExpense.objects.create(
            date=t, description="Fuel", amount=5000,
            recorded_by=self.gm, status="approved")
        DirectSalePayment.objects.create(
            date=t, material_type="maize", qty_sold=2, unit_price=9000,
            total_sale_value=18000, amount_received_cash=10000,
            balance=8000, buyer_name="Amina", recorded_by=self.gm)

    def figures(self, path):
        r = self.call("md1", "get", path)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]

    def test_report_today_cards_pagination_totals(self):
        self._seed_report()
        fig = self.figures("/api/v1/reports/")
        self.assertEqual(fig["period"], "today")
        self.assertEqual(fig["period_options"],
                         ["today", "week", "month", "custom"])
        cards = fig["cards"]
        self.assertEqual(cards["purchases"]["bags"], "50.00")
        self.assertEqual(
            cards["purchases"]["by_material"]["maize"]["num_bags"],
            "50.00")
        self.assertEqual(cards["expenses"]["amount"], "5000.00")
        self.assertEqual(cards["sales"]["direct_outstanding_balance"],
                         "8000.00")
        self.assertIn("stock", cards)
        # 25 receipts + expense + direct sale, 20 per page.
        self.assertEqual(fig["pagination"]["total_records"], 27)
        self.assertEqual(len(fig["records"]), 20)
        self.assertTrue(fig["pagination"]["has_next"])
        self.assertEqual(fig["pagination"]["next_page"], 2)
        # Totals cover the full period, not the page.
        self.assertEqual(fig["totals"]["records"], 27)
        self.assertEqual(fig["totals"]["by_type"]["raw_receipts"], 25)
        page2 = self.figures("/api/v1/reports/?page=2")
        self.assertEqual(len(page2["records"]), 7)
        self.assertTrue(page2["pagination"]["has_previous"])
        # Grouped by date, collapsed until tapped.
        self.assertEqual(fig["groups"][0]["date"],
                         self.today.isoformat())
        self.assertTrue(fig["groups"][0]["collapsed"])
        self.assertEqual(fig["groups"][0]["count"], 20)
        # Record tap opens its receipt.
        rec = next(r for r in fig["records"]
                   if r["record_type"] == "direct_sales")
        self.assertEqual(rec["status_label"], "Completed")
        self.assertEqual(rec["payment_status_label"], "Partial")
        self.assertEqual(rec["outstanding_balance"], "8000.00")
        self.assertFalse(rec["needs_action"])
        self.assertEqual(rec["receipt_path"],
                         f"/api/v1/direct-sales/{rec['record_id']}/")

    def test_report_filters_search_custom(self):
        self._seed_report()
        fig = self.figures(
            "/api/v1/reports/?period=custom"
            f"&start={self.today - timedelta(days=50)}"
            f"&end={self.today}&material=wheat")
        self.assertEqual(fig["period"], "custom")
        self.assertEqual(fig["totals"]["records"], 1)
        self.assertEqual(fig["records"][0]["material"], "wheat")
        # Card tap: category filter; search; role; type; status.
        fig = self.figures("/api/v1/reports/?category=purchases")
        self.assertEqual(fig["totals"]["records"], 25)
        fig = self.figures("/api/v1/reports/?q=Amina")
        self.assertEqual(fig["totals"]["records"], 1)
        self.assertEqual(fig["records"][0]["record_type"], "direct_sales")
        fig = self.figures("/api/v1/reports/?role=gm&status=completed")
        self.assertEqual(fig["totals"]["records"], 1)
        fig = self.figures("/api/v1/reports/?record_type=expenses")
        self.assertEqual(fig["totals"]["records"], 1)
        self.assertEqual(fig["records"][0]["fields"]["amount"], "5000.00")
        for period in ("week", "month"):
            fig = self.figures(f"/api/v1/reports/?period={period}")
            self.assertEqual(fig["period"], period)
            self.assertEqual(fig["cards"]["purchases"]["bags"], "50.00")
