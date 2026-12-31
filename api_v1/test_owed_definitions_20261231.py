"""Owed-to-company definitions (Sarah 2026-12-31).

GM owed = direct-sale money balance not sent to MD + Sales
Manager money with the GM not sent to MD. Unsold GM packs are
never debt; sent-unconfirmed is Pending separate; sent and
MD-confirmed is deducted. Direct/manager not-yet-sent each equal
that Send-to-MD source's Available. SM debt = sold money not
sent to GM + unsold packs value. Warehouse = unpaid packs at
the MD warehouse price. Total = the three components.
"""
from decimal import Decimal

from django.template.loader import render_to_string

from bag_stock.models import SalesManagerStock
from commerce.models import ReportedSale
from finished_store.models import WarehouseDelivery
from sales.models import (DirectSalePayment, GMRemittance,
                          SalesManagerPayment)

from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class OwedDefinitionTests(Base):
    def owed(self):
        r = self.get("md1", "/api/v1/money/summary/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["owed_to_company"]

    def seed(self):
        # SM: sold 1 pack (expected company money 8100, customer
        # unpaid inside it), 4 unsold packs still with him.
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10,
            packs=4)
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=1,
            unit_price=Decimal("9000"), total=Decimal("9000"),
            recorded_by=self.sm, buyer="Adaeze",
            amount_paid=Decimal("0"))
        # GM: 7 unsold packs (never debt) and a direct sale with
        # 10000 received, 5000 customer unpaid (not GM debt).
        SalesManagerStock.objects.create(
            officer=self.gm, material="maize", pack_size_kg=10,
            packs=7)
        DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=2,
            unit_price=Decimal("7500"),
            total_sale_value=Decimal("15000"),
            amount_received_cash=Decimal("10000"),
            balance=Decimal("5000"), buyer_name="Gate Buyer",
            recorded_by=self.gm)
        # Warehouse: 10 unpaid packs at MD price 8000.
        WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Kano Warehouse",
            state="Kano", material_type="maize", quantity=10,
            received_quantity=10, status="accepted",
            unit_price=Decimal("8000"), recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801")

    def test_components_and_total(self):
        self.seed()
        owed = self.owed()
        # SM debt = sold 8100 not sent + unsold 4 x 8100.
        self.assertEqual(D(owed["sm_sold_money_not_sent_to_gm"]),
                         D("8100"))
        self.assertEqual(D(owed["sm_unsold_packs_value"]),
                         D("32400"))
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D("40500"))
        # Warehouse = unpaid packs at MD price.
        self.assertEqual(D(owed["components"]["warehouses"]),
                         D("80000"))
        # GM = direct money received not sent only: unsold GM
        # packs and customer unpaid excluded.
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("10000"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("0"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("10000"))
        self.assertEqual(
            sum(D(v) for v in owed["components"].values()),
            D(owed["owed_total"]))
        self.assertEqual(D(owed["owed_total"]), D("130500"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["md_owing"]), D("0"))

    def test_not_yet_sent_equals_send_to_md_source_available(self):
        self.seed()
        # SM money confirmed to the GM: manager source holds it.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        # Pending SM send: still SM sold debt, not yet GM's.
        owed = self.owed()
        self.assertEqual(D(owed["sm_sold_money_not_sent_to_gm"]),
                         D("8100"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("0"))
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/confirm/",
                      {"amount": "8100"})
        self.assertEqual(r.status_code, 200, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D("32400"))  # unsold packs only
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("10000"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("8100"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("18100"))
        # Each not-yet-sent figure equals its Send-to-MD source
        # Available on the GM's own custody totals.
        totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s
                   for s in totals["send_to_md_sources"]}
        self.assertEqual(
            D(sources["direct_sales"]["available"]),
            D(owed["direct_not_yet_sent_to_md"]))
        self.assertEqual(
            D(sources["sales_manager_money"]["available"]),
            D(owed["manager_not_yet_sent_to_md"]))
        self.assertEqual(D(totals["owes_company"]),
                         D(owed["components"]["general_manager"]))
        # SM custody owes = sold not sent (0) + unsold value.
        sm_totals = self.custody("sm1")["totals"]
        self.assertEqual(D(sm_totals["owes_company"]), D("32400"))
        self.assertEqual(D(sm_totals["unsold_packs_value"]),
                         D("32400"))

    def test_send_pending_separate_confirm_deducts_once(self):
        self.seed()
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/confirm/",
                  {"amount": "8100"})
        # GM sends part of the direct money: Pending separate,
        # GM debt and total fall at once, MD owes nothing.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "4000",
                       "source": "direct_sales"})
        self.assertEqual(r.status_code, 201, r.content)
        send_id = r.json()["data"]["id"]
        owed = self.owed()
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("6000"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("8100"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("14100"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("4000"))
        self.assertEqual(D(owed["md_owing"]), D("0"))
        self.assertEqual(D(owed["owed_total"]), D("126500"))
        totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s
                   for s in totals["send_to_md_sources"]}
        self.assertEqual(D(sources["direct_sales"]["available"]),
                         D("6000"))
        self.assertEqual(D(sources["direct_sales"]["pending"]),
                         D("4000"))
        # MD confirms: deducted for good, Pending clears, and the
        # GM figure does not move a second time.
        r = self.post("md1",
                      f"/api/v1/money-handovers/{send_id}/confirm/",
                      {"amount": "4000"})
        self.assertEqual(r.status_code, 200, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["gm_to_md_confirmed"]), D("4000"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("14100"))
        self.assertEqual(D(owed["owed_total"]), D("126500"))
        # Manager source send + confirm deducts the same way.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100",
                       "source": "sales_manager_money"})
        send_id = r.json()["data"]["id"]
        owed = self.owed()
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("0"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("8100"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("6000"))
        self.post("md1",
                  f"/api/v1/money-handovers/{send_id}/confirm/",
                  {"amount": "8100"})
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("6000"))
        self.assertEqual(
            sum(D(v) for v in owed["components"].values()),
            D(owed["owed_total"]))

    def test_warehouse_result_reduces_unpaid_packs(self):
        self.seed()
        r = self.post("gm1", "/api/v1/warehouse-results/", {
            "warehouse_name": "Kano Warehouse", "material": "maize",
            "amount_paid": "24000", "payment_type": "partial",
            "method": "transfer"})
        self.assertIn(r.status_code, (200, 201), r.content)
        owed = self.owed()
        # 3 packs paid for; 7 unpaid packs x 8000 remain.
        self.assertEqual(D(owed["components"]["warehouses"]),
                         D("56000"))
        self.assertEqual(D(owed["owed_total"]), D("106500"))

    def test_website_breakdown_and_separators(self):
        self.seed()
        from operations.website_balances import owed_breakdown
        owed = owed_breakdown()
        self.assertEqual(owed["sales_managers"], D("40500"))
        self.assertEqual(owed["sm_sold_not_sent"], D("8100"))
        self.assertEqual(owed["sm_unsold_value"], D("32400"))
        self.assertEqual(owed["warehouses"], D("80000"))
        self.assertEqual(owed["general_manager"], D("10000"))
        self.assertEqual(owed["direct_not_yet_sent"], D("10000"))
        self.assertEqual(owed["manager_not_yet_sent"], D("0"))
        self.assertEqual(owed["total"], D("130500"))
        html = render_to_string("includes/owed_breakdown.html",
                                {"owed": owed})
        self.assertIn("₦130,500", html)
        self.assertIn("₦40,500", html)
        self.assertIn("Sold money not sent to GM ₦8,100", html)
        self.assertIn("unsold packs ₦32,400", html)
        self.assertIn("Direct sales ₦10,000", html)
        self.assertIn("not yet sent to MD", html)
        self.assertNotIn("unsold company packs with the GM", html)

    def test_website_legacy_sends_move_owed(self):
        self.seed()
        # SM payment recorded on the website, GM confirms it:
        # sold part moves SM -> GM, unsold stays SM debt.
        SalesManagerPayment.objects.create(
            date=TODAY, sales_manager=self.sm,
            amount_cash=Decimal("8100"), recorded_by=self.sm,
            status="confirmed", confirmed_by=self.gm)
        owed = self.owed()
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D("32400"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]),
                         D("8100"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("18100"))
        # GM remittance recorded on the website: Pending
        # separate until the MD confirms, then deducted.
        remittance = GMRemittance.objects.create(
            date=TODAY, amount_cash=Decimal("10000"),
            recorded_by=self.gm, status="pending_md")
        owed = self.owed()
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("0"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("10000"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("8100"))
        remittance.status = "confirmed"
        remittance.confirmed_by = self.md
        remittance.save()
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("0"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("8100"))
        # Send-to-MD source Available agrees.
        totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s
                   for s in totals["send_to_md_sources"]}
        self.assertEqual(D(sources["direct_sales"]["available"]),
                         D("0"))
        self.assertEqual(
            D(sources["sales_manager_money"]["available"]),
            D("8100"))
        # The website's aggregate-only direct figure equals the
        # pool Available exactly.
        from sales.views import (get_gm_direct_money_outstanding,
                                 get_gm_direct_money_pending)
        self.assertEqual(get_gm_direct_money_outstanding(self.gm),
                         0.0)
        self.assertEqual(get_gm_direct_money_pending(self.gm), 0.0)
