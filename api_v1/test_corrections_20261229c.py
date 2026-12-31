"""Sarah corrections 2026-12-29c (server side).

3 shortage waiting MD + MD close/send-back; 7 MD price loading/422;
9/11/12 SM packs/commission/report; 13-15 GM money Partial +
needs-action; 16-22 MD history/owed/sales/audit/notifications/
who-holds/custodians; 1/2 dashboard stages null + split pending.
"""
import json
from decimal import Decimal

from bag_stock.models import (BagPosition, CleaningJob,
                              FinishedStoreStock, SalesGoodsHandover,
                              SalesManagerStock)
from commerce.models import MoneyHandover, ReportedSale
from pricing.models import PriceConfig
from sales.models import DirectSalePayment

from .models import Notification
from .test_corrections_20261229 import Base


def D(v):
    return Decimal(str(v))


class ShortageFlowTests(Base):
    def _cleaning_shortage(self):
        for loc in ("raw_store", "cleaning", "clean_store"):
            BagPosition.objects.update_or_create(
                material="maize", location=loc, defaults={"bags": 100})
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "Abdullahi",
                       "issued_bags": 20, "date": "2026-12-20"})
        self.assertEqual(r.status_code, 201, r.content)
        jid = r.json()["data"]["id"]
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 17, "return_type": "final",
                       "shortage_confirmed": True,
                       "reason": "Three bags torn",
                       "date": "2026-12-22"})
        self.assertEqual(r.status_code, 201, r.content)
        return jid

    def test_cleaning_shortage_waits_for_md_then_ok_close(self):
        jid = self._cleaning_shortage()
        job = CleaningJob.objects.get(pk=jid)
        self.assertEqual(job.status, "shortage_waiting_md")
        self.assertEqual(job.shortage_qty, 3)
        # Missing bags excluded from With cleaners.
        cleaning = BagPosition.objects.get(material="maize",
                                           location="cleaning")
        self.assertEqual(cleaning.bags, 100)  # 100+20-17-3
        r = self.get("md1", f"/api/v1/cleaning-jobs/{jid}/")
        out = r.json()["data"]
        self.assertEqual(out["status"], "shortage_waiting_md")
        self.assertEqual(out["status_label"], "Shortage: waiting for MD")
        self.assertEqual(out["action_label"], "Review")
        self.assertEqual(
            [a["label"] for a in out["md_actions"]],
            ["OK, close", "Send back for correction"])
        # MD notified + in needs-action with receipt/staff/material.
        self.assertTrue(Notification.objects.filter(
            user_id=self.md.pk).exists())
        r = self.get("md1", "/api/v1/handovers/incoming/")
        rows = [x for x in r.json()["data"]["needs_action"]
                if x["type"] == "cleaning-jobs" and x["id"] == jid]
        self.assertEqual(len(rows), 1, r.content)
        self.assertEqual(rows[0]["receipt_number"], f"CLN-{jid}")
        self.assertEqual(rows[0]["material"], "maize")
        self.assertEqual(rows[0]["quantity"], 3)
        self.assertEqual(rows[0]["action_label"], "Review")
        # Only MD may decide.
        r = self.post("gm1",
                      f"/api/v1/cleaning-jobs/{jid}/shortage-decision/",
                      {"decision": "close"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1",
                      f"/api/v1/cleaning-jobs/{jid}/shortage-decision/",
                      {"decision": "close"})
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(out["status"], "closed_with_shortage")
        self.assertEqual(out["status_label"], "Closed with shortage")
        # Decided: out of MD needs-action.
        r = self.get("md1", "/api/v1/handovers/incoming/")
        rows = [x for x in r.json()["data"]["needs_action"]
                if x["type"] == "cleaning-jobs" and x["id"] == jid]
        self.assertEqual(rows, [])

    def test_shortage_send_back_reopens_and_restores(self):
        jid = self._cleaning_shortage()
        r = self.post("md1",
                      f"/api/v1/cleaning-jobs/{jid}/shortage-decision/",
                      {"decision": "return"})
        self.assertEqual(r.status_code, 422, r.content)  # reason req
        r = self.post("md1",
                      f"/api/v1/cleaning-jobs/{jid}/shortage-decision/",
                      {"decision": "return",
                       "reason": "Recount with the cleaner"})
        self.assertEqual(r.status_code, 200, r.content)
        job = CleaningJob.objects.get(pk=jid)
        self.assertEqual(job.status, "in_progress")
        self.assertEqual(job.shortage_qty, 0)
        cleaning = BagPosition.objects.get(material="maize",
                                           location="cleaning")
        self.assertEqual(cleaning.bags, 103)  # shortage credited back
        # Shortage can be re-recorded.
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 1, "return_type": "final",
                       "shortage_confirmed": True,
                       "reason": "Confirmed torn",
                       "date": "2026-12-23"})
        self.assertEqual(r.status_code, 201, r.content)
        job.refresh_from_db()
        self.assertEqual(job.status, "shortage_waiting_md")
        self.assertEqual(job.shortage_qty, 2)

    def test_handover_shortage_waits_for_md(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 10,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"received_packs": 8, "entry_type": "final",
                       "shortage_confirmed": True,
                       "reason": "Two packs missing"})
        self.assertIn(r.status_code, (200, 201), r.content)
        h = SalesGoodsHandover.objects.get(pk=hid)
        self.assertEqual(h.status, "shortage_waiting_md")
        self.assertEqual(h.shortage_qty, 2)
        r = self.post("md1",
                      f"/api/v1/sales-handovers/{hid}/shortage-decision/",
                      {"decision": "close"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"],
                         "closed_with_shortage")


class PriceTests(Base):
    def test_finished_store_loads_sm_locked_price(self):
        r = self.get(
            "fin1",
            "/api/v1/direct-sales/price/?channel=sales_manager"
            "&material=maize&pack_size_kg=10")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["channel"], "sales_manager")
        self.assertEqual(D(data["price_per_pack"]), Decimal("9000"))
        self.assertEqual(D(data["unit_price"]), Decimal("9000"))
        self.assertTrue(data["price_locked"])
        self.assertTrue(data["price_set"])
        r = self.get("fin1", "/api/v1/prices/")
        self.assertEqual(r.status_code, 200, r.content)

    def test_sales_handover_uses_md_price_and_422_when_unset(self):
        FinishedStoreStock.objects.create(material="wheat",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "wheat", "packs": 5,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["price_per_pack"]), Decimal("10000"))
        self.assertEqual(D(data["value"]), Decimal("50000"))
        PriceConfig.objects.filter(channel="sales_manager",
                                   material_type="maize").delete()
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 5,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(r.json()["code"], "md_price_not_set")


class SalesManagerTests(Base):
    def _sm_sales(self):
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=10)
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="wheat",
                                         pack_size_kg=10, packs=10)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 2,
                   "customer_name": "Adaeze"})
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "wheat", "packs": 3,
                   "customer_name": "Bello"})

    def test_packs_total_and_commission_by_material(self):
        self._sm_sales()
        custody = self.custody("sm1")
        totals = custody["totals"]
        self.assertEqual(
            D(totals["packs_by_material"]["maize"])
            + D(totals["packs_by_material"]["wheat"]),
            D(totals["total_packs"]))
        self.assertEqual(D(totals["total_packs"]), Decimal("15"))
        # Maize 2x9000x10% = 1800; wheat 3x10000x5% = 1500.
        self.assertEqual(D(totals["commission_maize"]),
                         Decimal("1800"))
        self.assertEqual(D(totals["commission_wheat"]),
                         Decimal("1500"))
        self.assertEqual(
            D(totals["commission_by_material"]["maize"])
            + D(totals["commission_by_material"]["wheat"]),
            D(totals["commission_total"]))
        keys = {b["key"] for b in custody["balances"]}
        self.assertIn("commission_maize", keys)
        self.assertIn("commission_wheat", keys)
        # History: sale packs out + commission by material.
        kinds = {(h["kind"], h.get("material"))
                 for h in custody["history"]}
        self.assertIn(("sale_packs_out", "maize"), kinds)
        self.assertIn(("commission_retained", "wheat"), kinds)

    def test_sm_report_reconciles(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=50)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 10,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        hid = r.json()["data"]["id"]
        self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                  {"received_packs": 10, "entry_type": "full"})
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 2,
                   "customer_name": "Adaeze"})
        # Expected company money: 2 x 9000 x 90% = 16200.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16200"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.get("sm1", "/api/v1/reports/sales-manager/?period=all")
        self.assertEqual(r.status_code, 200, r.content)
        fig = r.json()["data"]["figures"]
        self.assertEqual(D(fig["goods_received_packs"]), Decimal("10"))
        self.assertEqual(D(fig["goods_received_by_material"]["maize"]),
                         Decimal("10"))
        self.assertEqual(D(fig["money_sent"]), Decimal("16200"))
        self.assertEqual(D(fig["packs_in_hand"]), Decimal("8"))
        self.assertEqual(D(fig["commission_maize"]), Decimal("1800"))


class MoneyConfirmationTests(Base):
    def _sm_owes(self, packs=2):
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=10)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": packs,
                   "customer_name": "Adaeze"})
        # Expected: packs x 9000 x 90%.

    def test_shortfall_partial_still_owing_out_of_needs_action(self):
        self._sm_owes(2)  # expected 16200
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "13650"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "13650", "entry_type": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.get("gm1", f"/api/v1/money-handovers/{mid}/")
        data = r.json()["data"]
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["status_label"], "Partial")
        self.assertEqual(D(data["still_owing"]), Decimal("2550"))
        self.assertEqual(D(data["still_expected"]), Decimal("2550"))
        # Out of GM needs-action.
        r = self.get("gm1", "/api/v1/handovers/incoming/")
        rows = [x for x in r.json()["data"]["needs_action"]
                if x["type"] == "money-handovers" and x["id"] == mid]
        self.assertEqual(rows, [])
        # Additional money sent -> needs action again.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "2550"})
        self.assertEqual(r.status_code, 201, r.content)
        mid2 = r.json()["data"]["id"]
        r = self.get("gm1", "/api/v1/handovers/incoming/")
        rows = [x for x in r.json()["data"]["needs_action"]
                if x["type"] == "money-handovers" and x["id"] == mid2]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["receipt_number"], f"MON-{mid2}")
        self.assertTrue(rows[0]["staff_name"])

    def test_part_confirmed_money_out_of_needs_action(self):
        self._sm_owes(2)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16200"})
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "10000", "entry_type": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.get("gm1", "/api/v1/handovers/incoming/")
        rows = [x for x in r.json()["data"]["needs_action"]
                if x["type"] == "money-handovers" and x["id"] == mid]
        self.assertEqual(rows, [])
        r = self.get("gm1", f"/api/v1/money-handovers/{mid}/")
        data = r.json()["data"]
        self.assertEqual(data["status_label"], "Partial")
        self.assertEqual(D(data["still_owing"]), Decimal("6200"))


class MdOwedSalesTests(Base):
    def test_owed_no_double_count_and_sales_split(self):
        # SM sale expected 8100; GM confirms (held, not yet MD).
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=5)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                  {"amount": "8100", "entry_type": "full"})
        # Direct sale expected 15000, unsold GM packs 2 maize.
        SalesManagerStock.objects.create(officer=self.gm,
                                         material="maize",
                                         pack_size_kg=10, packs=4)
        self.post("gm1", "/api/v1/direct-sales/",
                  {"material_type": "maize", "qty_sold": 2,
                   "buyer_name": "Direct Buyer",
                   "amount_paid": "15000", "payment_method": "cash",
                   "payment_status": "full"})
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(r.status_code, 200, r.content)
        owed = r.json()["data"]["figures"]["owed_to_company"]
        # 2026-12-31: GM confirmed the SM 8100, so the sold part
        # moved from the Sales Manager component to the GM
        # component (no double count). SM debt still includes
        # his 4 unsold packs at expected company value 8100.
        self.assertEqual(D(owed["sm_sold_money_not_sent_to_gm"]),
                         Decimal("0"))
        self.assertEqual(D(owed["sm_unsold_packs_value"]),
                         Decimal("32400"))
        self.assertEqual(D(owed["sm_owing"]), Decimal("32400"))
        self.assertEqual(D(owed["gm_held_confirmed_sm_money"]),
                         Decimal("8100"))
        # Direct sub-part: sold 15000 held (unsold excluded).
        self.assertEqual(D(owed["direct_owing"]), Decimal("15000"))
        # GM component = direct 15000 + confirmed SM 8100.
        self.assertEqual(D(owed["gm_owing"]), Decimal("23100"))
        self.assertEqual(D(owed["owed_to_company_total"]),
                         Decimal("55500"))
        # GM sends SM money to MD; MD confirms -> SM owing falls.
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100",
                       "source": "sales_manager_money"})
        self.assertEqual(r.status_code, 201, r.content)
        mid2 = r.json()["data"]["id"]
        self.post("md1", f"/api/v1/money-handovers/{mid2}/receipts/",
                  {"amount": "8100", "entry_type": "full"})
        r = self.get("md1", "/api/v1/dashboards/md/")
        owed = r.json()["data"]["figures"]["owed_to_company"]
        # Sent to MD (Pending) then MD-confirmed: GM component
        # falls by 8100 once, SM unsold debt stays, MD owes 0.
        self.assertEqual(D(owed["sm_owing"]), Decimal("32400"))
        self.assertEqual(D(owed["gm_owing"]), Decimal("15000"))
        self.assertEqual(D(owed["gm_to_md_pending"]), Decimal("0"))
        self.assertEqual(D(owed["md_owing"]), Decimal("0"))
        self.assertEqual(D(owed["owed_to_company_total"]),
                         Decimal("47400"))
        # Sales report SM + direct = total.
        r = self.get("md1", "/api/v1/reports/sales/?period=all")
        self.assertEqual(r.status_code, 200, r.content)
        chan = r.json()["data"]["figures"]["sales_by_channel"]
        self.assertEqual(
            D(chan["sales_managers"]["amount"])
            + D(chan["direct"]["amount"]),
            D(chan["total"]["amount"]))
        self.assertEqual(
            D(chan["sales_managers"]["packs"])
            + D(chan["direct"]["packs"]),
            D(chan["total"]["packs"]))

    def test_md_history_and_audit_labels(self):
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=5)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        custody = self.custody("md1")
        kinds = {h["kind"] for h in custody["history"]}
        self.assertIn("manager_sale_money", kinds)
        self.assertIn("expected_goods_sold", kinds)
        r = self.get("md1", "/api/v1/audit/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["data"]
        if rows:
            self.assertIn("record_label", rows[0])
            self.assertIn("action_label", rows[0])
            self.assertIn("device_name", rows[0])


class NotificationTests(Base):
    def test_unread_vs_needs_action_and_decided_excluded(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 5,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        hid = r.json()["data"]["id"]
        r = self.get("sm1", "/api/v1/notifications/?filter=needs_action")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        rows = [n for n in body["data"]
                if n.get("record_id") == hid]
        self.assertTrue(rows, body)
        self.assertEqual(rows[0]["receipt_number"], f"SAL-{hid}")
        self.assertEqual(rows[0]["material"], "maize")
        self.assertTrue(rows[0]["target_route"])
        meta = body.get("meta") or body
        needs_before = meta.get("needs_action_count")
        self.assertGreaterEqual(needs_before, 1)
        # Reading does not decide.
        nid = rows[0]["id"]
        r = self.get("sm1", f"/api/v1/notifications/{nid}/")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get("sm1", "/api/v1/notifications/?filter=needs_action")
        rows = [n for n in r.json()["data"]
                if n.get("record_id") == hid]
        self.assertTrue(rows)
        self.assertEqual(
            (r.json().get("meta") or r.json()).get(
                "needs_action_count"),
            needs_before)
        # Decide -> excluded from needs-action list.
        self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                  {"received_packs": 5, "entry_type": "full"})
        r = self.get("sm1", "/api/v1/notifications/?filter=needs_action")
        rows = [n for n in r.json()["data"]
                if n.get("record_id") == hid]
        self.assertEqual(rows, [])


class WhoHoldsCustodiansTests(Base):
    def test_who_holds_and_custodians_real(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=79865)
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "packs": 7,
                       "pack_size_kg": 10,
                       "recipient_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=5)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        r = self.get("md1", "/api/v1/oversight/")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()["data"]
        who = body["who_holds_what"]
        goods = [x for x in who if x["type"] == "sales-handovers"
                 and x["id"] == hid]
        self.assertEqual(len(goods), 1)
        self.assertEqual(goods[0]["quantity"], 7)
        self.assertTrue(goods[0]["sender_name"])
        self.assertTrue(goods[0]["receiver_name"])
        self.assertTrue(goods[0]["date"] or goods[0]["created_at"])
        money = [x for x in who if x["type"] == "money-handovers"
                 and x["id"] == mid]
        self.assertEqual(len(money), 1)
        self.assertEqual(D(money[0]["amount"]), Decimal("8100"))
        custodians = body["custodians"]
        fin = [c for c in custodians if c["id"] == self.fin.pk][0]
        self.assertTrue(fin["name"])
        self.assertNotEqual(fin["name"], "Staff member")
        self.assertTrue(fin["initials"])
        self.assertEqual(fin["role_title"],
                         "Finished Goods Store Officer")
        self.assertEqual(D(fin["holdings"]["packs"]["total"]),
                         Decimal("79865"))
        # Staff detail balances + history.
        r = self.get("md1", f"/api/v1/staff/{self.fin.pk}/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertTrue(data["balances"])
        self.assertIn("history", data)
        self.assertEqual(D(data["holdings"]["packs"]["total"]),
                         Decimal("79865"))
        # Custodian detail endpoint.
        r = self.get("md1",
                     f"/api/v1/oversight/custodians/{self.fin.pk}/")
        self.assertEqual(r.status_code, 200, r.content)
        fig = r.json()["data"]["figures"]
        self.assertEqual(D(fig["holdings"]["packs"]["total"]),
                         Decimal("79865"))


class DashboardStageTests(Base):
    def test_stages_null_or_figure_never_not_shown(self):
        BagPosition.objects.create(material="maize",
                                   location="cleaning", bags=11)
        BagPosition.objects.create(material="wheat",
                                   location="cleaning", bags=4)
        r = self.get("sm1", "/api/v1/dashboards/sales-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("Not shown", r.content.decode())
        fig = r.json()["data"]["figures"]
        stages = {s["stage"]: s for s in fig["dashboard_stages"]}
        self.assertIsNone(stages["raw"]["value"])
        self.assertIsNotNone(stages["sales"]["value"])
        wc = fig["with_cleaners"]
        self.assertEqual(D(wc["maize"]), Decimal("11"))
        self.assertEqual(D(wc["wheat"]), Decimal("4"))
        self.assertIn("pending_maize", wc)
        bran = fig["bran_stage"]
        self.assertIn("pending_wheat", bran)


class AppContractTests(Base):
    def test_to_company_direct_sales_issue_pending_accept(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/direct-sales-issues/",
                      {"recipient": self.gm.pk,
                       "recipient_id": self.gm.pk,
                       "recipient_role": "gm",
                       "material": "maize", "material_type": "maize",
                       "pack_size_kg": "10", "packs": 6,
                       "quantity": 6, "date": "2026-12-29"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "pending")
        # Company price snapshot: 6 x 7500.
        self.assertEqual(D(data["price_per_pack"]), Decimal("7500"))
        self.assertEqual(D(data["value"]), Decimal("45000"))
        hid = data["id"]
        r = self.post("gm1",
                      f"/api/v1/direct-sales-issues/{hid}/accept/",
                      {"received_packs": 6, "entry_type": "full"})
        self.assertIn(r.status_code, (200, 201), r.content)
        stock = SalesManagerStock.objects.get(officer=self.gm,
                                              material="maize")
        self.assertEqual(stock.packs, 6)

    def test_price_alias_endpoints(self):
        for path in ("/api/v1/prices/current/?channel=sales_manager"
                     "&material=wheat",
                     "/api/v1/sales-handovers/price/?material=wheat"):
            r = self.get("fin1", path)
            self.assertEqual(r.status_code, 200, (path, r.content))
            self.assertEqual(D(r.json()["data"]["price_per_pack"]),
                             Decimal("10000"))

    def test_warehouse_state_required_field_error(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=20)
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"material": "maize", "quantity": 5,
                       "warehouse_name": "Kano Warehouse",
                       "driver_name": "Driver",
                       "driver_phone": "0800",
                       "receiver_name": "Receiver",
                       "receiver_phone": "0801"})
        self.assertEqual(r.status_code, 422, r.content)
        fields = r.json()["fields"]
        self.assertIn("warehouse_id", fields)

    def test_owed_breakdown_non_overlapping(self):
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=5)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        SalesManagerStock.objects.create(officer=self.gm,
                                         material="maize",
                                         pack_size_kg=10, packs=4)
        self.post("gm1", "/api/v1/direct-sales/",
                  {"material_type": "maize", "qty_sold": 2,
                   "buyer_name": "Gate Buyer",
                   "amount_paid": "10000", "payment_method": "cash",
                   "payment_status": "partial"})
        r = self.get("md1", "/api/v1/dashboards/md/")
        owed = r.json()["data"]["figures"]["owed_to_company"]
        # 2026-12-31 one definition: three components sum to the
        # total; customer unpaid (SM 8100 + direct 5000) is a
        # subset inside the SM/GM components, never added again.
        self.assertEqual(
            D(owed["components"]["sales_managers"])
            + D(owed["components"]["warehouses"])
            + D(owed["components"]["general_manager"]),
            D(owed["owed_total"]))
        self.assertEqual(D(owed["owed_total"]),
                         D(owed["owed_to_company_total"]))
        self.assertEqual(D(owed["with_customers"]),
                         Decimal("13100"))
