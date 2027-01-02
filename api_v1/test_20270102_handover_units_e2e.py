"""Sarah 2027-01-02 (server): handover actor/status/actions, units,
GM duplicate packs cards, and a full-chain simulation with distinct
figures at every step.

Chain: Procurement -> cleaning -> Production (milling/packaging) ->
Finished Store -> Sales Manager/team/customer + GM direct + warehouse
+ bran + money SM -> GM -> MD confirm. Available/Pending/in-hand/owed
and dashboard = detail are asserted at each step; the step table is
printed for the delivery report.
"""
from decimal import Decimal

from bag_stock.models import (BagPosition, FinishedProductionStock,
                              FinishedStoreStock, ProductionTransfer,
                              SalesManagerStock)
from production.models import BranReceipt

from .models import Notification
from .test_corrections_20261229 import Base, TODAY
from .test_custody_batch import PW

D = lambda v: Decimal(str(v))


class HandoverContractTests(Base):
    """Waiting receiver actionable; sender Pending; shortage only
    when a shortage quantity was genuinely ticked; unit everywhere."""

    def detail(self, who, resource, rid):
        r = self.get(who, f"/api/v1/{resource}/{rid}/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def needs_row(self, who, resource, rid):
        r = self.get(who, "/api/v1/handovers/incoming/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["data"]["figures"]["needs_action"]
        match = [x for x in rows
                 if x.get("resource") == resource and x.get("id") == rid]
        self.assertEqual(len(match), 1, (resource, rid, rows))
        return match[0]

    def assert_waiting(self, out, unit, qty):
        self.assertEqual(out["viewer_status"], "waiting", out)
        self.assertEqual(out["status_label"],
                         "Waiting for your decision", out)
        self.assertTrue(out["needs_action"], out)
        self.assertEqual(out["action_label"], "Accept", out)
        self.assertEqual([a["action"] for a in out["actions"]],
                         ["accept", "part_accept", "reject"], out)
        self.assertTrue(out["can_accept"] and out["can_part_accept"]
                        and out["can_reject"], out)
        self.assertEqual(out["unit"], unit, out)
        self.assertEqual(D(out["quantity"]), D(qty), out)
        self.assertEqual(out["quantity_label"], f"{qty} {unit}", out)
        self.assertFalse(out["shortage_confirmed"], out)
        self.assertFalse(out["shortage_waiting_md"], out)
        self.assertFalse(out["md_decision_required"], out)
        self.assertIsNone(out["shortage_status"], out)

    def assert_sender_pending(self, out, unit, qty):
        self.assertEqual(out["viewer_status"], "pending", out)
        self.assertEqual(out["status_label"], "Pending", out)
        self.assertFalse(out["needs_action"], out)
        self.assertEqual(out["actions"], [], out)
        self.assertEqual(out["unit"], unit, out)
        self.assertEqual(out["quantity_label"], f"{qty} {unit}", out)

    def test_production_bags_waiting_not_shortage(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=31)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 17,
                       "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 201, r.content)
        hid = r.json()["data"]["id"]
        # Receiver detail: Waiting for your decision, Accept/part/
        # reject, 17 bags -- NOT shortage, NOT Done.
        self.assert_waiting(
            self.detail("prod1", "production-handovers", hid),
            "bags", 17)
        # Sender detail: Pending, no actions.
        self.assert_sender_pending(
            self.detail("raw1", "production-handovers", hid),
            "bags", 17)
        # Needs-action row agrees with detail and opens this record.
        row = self.needs_row("prod1", "production-handovers", hid)
        self.assertEqual(row["status_label"],
                         "Waiting for your decision")
        self.assertEqual(row["action_label"], "Accept")
        self.assertEqual(row["unit"], "bags")
        self.assertEqual(row["quantity"], 17)
        self.assertEqual(row["quantity_label"], "17 bags")
        self.assertEqual(row["target_route"],
                         f"/api/v1/production-handovers/{hid}/")
        self.assertEqual([a["action"] for a in row["actions"]],
                         ["accept", "part_accept", "reject"])
        # Notification agrees: unit + quantity + route + Accept.
        notes = [n for n in Notification.objects.filter(
            user_id=self.prod.pk, kind="handover_waiting")]
        self.assertTrue(notes)
        r = self.get("prod1", "/api/v1/notifications/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["data"]
        if isinstance(rows, dict):
            rows = rows.get("results") or rows.get("notifications") or []
        mine = [x for x in rows
                if x.get("target_record_id") == hid
                and x.get("target_resource") == "production-handovers"]
        self.assertTrue(mine, rows)
        note = mine[0]
        self.assertEqual(note["unit"], "bags")
        self.assertEqual(note["quantity"], 17)
        self.assertEqual(note["quantity_label"], "17 bags")
        self.assertEqual(note["action_label"], "Accept")
        self.assertEqual(note["status_label"],
                         "Waiting for your decision")
        self.assertTrue(note["needs_action"])
        # Part accept: remainder still waiting for receiver decision.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 11, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        out = self.detail("prod1", "production-handovers", hid)
        self.assert_waiting(out, "bags", 6)
        self.assertTrue(out["part_received"])

    def test_all_handover_types_units_and_actors(self):
        # Finished: packs.
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10,
            packs=43)
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 29, "recipient": self.fin.pk})
        self.assertEqual(r.status_code, 201, r.content)
        fid = r.json()["data"]["id"]
        self.assert_waiting(
            self.detail("fin1", "finished-handovers", fid), "packs", 29)
        self.assert_sender_pending(
            self.detail("prod1", "finished-handovers", fid), "packs", 29)
        self.post("fin1", f"/api/v1/finished-handovers/{fid}/accept/",
                  {"received_packs": 29, "entry_type": "full"})
        # Sales: packs.
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 19, "recipient": self.sm.pk})
        sid = r.json()["data"]["id"]
        self.assert_waiting(
            self.detail("sm1", "sales-handovers", sid), "packs", 19)
        self.post("sm1", f"/api/v1/sales-handovers/{sid}/accept/",
                  {"received_packs": 19, "entry_type": "full"})
        # Warehouse: packs, GM is the deciding receiver.
        self._call("put", "md1", "/api/v1/warehouse-prices/",
                   {"maize_price": "8200", "wheat_price": "8700"})
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Kano depot", "state": "Kano"})
        _wh_id = r.json()["data"]["id"]
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"warehouse_id": _wh_id,
                       "warehouse_name": "Kano depot", "state": "Kano",
                       "delivery_name": "Supply", "supply_to": "Receiver",
                       "supply_to_phone": "0800", "driver_name": "Driver",
                       "driver_phone": "0801", "quantity": 7,
                       "material": "maize"})
        self.assertEqual(r.status_code, 201, r.content)
        wid = r.json()["data"]["id"]
        self.assert_waiting(
            self.detail("gm1", "warehouse-deliveries", wid), "packs", 7)
        row = self.needs_row("gm1", "warehouse-deliveries", wid)
        self.assertEqual((row["unit"], row["quantity"],
                          row["action_label"]), ("packs", 7, "Accept"))
        # Bran: bags, GM decides.
        BranReceipt.objects.create(date=TODAY, material_type="maize",
                                   qty_sacks=23, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "0800", "bags": 13})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        r = self.get("gm1", f"/api/v1/bran/collections/{cid}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_waiting(r.json()["data"], "bags", 13)
        row = self.needs_row("gm1", "bran-collections", cid)
        self.assertEqual((row["unit"], row["quantity"]),
                         ("bags", 13))
        # Money: naira, Confirm.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 2,
                       "customer_name": "Adaeze"})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "16200"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        out = self.detail("gm1", "money-handovers", mid)
        self.assertEqual(out["status_label"],
                         "Waiting for your decision", out)
        self.assertTrue(out["needs_action"], out)
        self.assertEqual(out["action_label"], "Confirm", out)
        self.assertEqual(out["unit"], "naira", out)
        self.assertEqual(out["quantity_label"], "₦16200.00", out)
        out = self.detail("sm1", "money-handovers", mid)
        self.assertEqual(out["status_label"], "Pending", out)
        self.assertFalse(out["needs_action"], out)

    def test_genuine_shortage_only(self):
        BagPosition.objects.create(material="wheat",
                                   location="clean_store", bags=9)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "wheat", "bags": 9,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        # Full entry short by 2 WITH shortage ticked = genuine.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 7, "entry_type": "full",
                       "shortage_confirmed": True,
                       "shortage_reason": "2 bags torn"})
        self.assertEqual(r.status_code, 200, r.content)
        out = self.detail("prod1", "production-handovers", hid)
        self.assertEqual(out["status"], "shortage_waiting_md")
        self.assertEqual(out["status_label"], "Shortage: waiting for MD")
        self.assertTrue(out["shortage_confirmed"])
        self.assertEqual(out["shortage_quantity"], 2)
        self.assertFalse(out["needs_action"])  # MD acts, not receiver
        out_md = self.detail("md1", "production-handovers", hid)
        self.assertTrue(out_md["needs_action"])
        self.assertEqual(out_md["action_label"], "Review")
        row = self.needs_row("md1", "production-handovers", hid)
        self.assertEqual((row["unit"], row["quantity"],
                          row["action_label"]), ("bags", 2, "Review"))
        # Legacy zero-quantity shortage status = no shortage ticked:
        # receiver still waiting, never shortage/Done.
        legacy = ProductionTransfer.objects.create(
            date=TODAY, material="wheat", bags=4, sent_by=self.raw,
            recipient=self.prod, status="shortage_waiting_md",
            shortage_qty=0)
        out = self.detail("prod1", "production-handovers", legacy.pk)
        self.assert_waiting(out, "bags", 4)
        self.assertEqual(out["status"], "pending")

    def test_website_production_detail_waiting_bags_accept(self):
        from django.test import Client
        from django.urls import reverse
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=31)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 17,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        c = Client()
        r = c.post(reverse("login"),
                   {"username": "prod1", "password": PW})
        self.assertEqual(r.status_code, 302, r.content)
        page = c.get(reverse("operations:production_decide",
                             kwargs={"pk": hid}))
        self.assertEqual(page.status_code, 200, page.content)
        self.assertContains(page, "Waiting for your decision")
        self.assertContains(page, "17 bags")
        self.assertContains(page, "Accept handover")
        self.assertContains(page, "Reject handover")
        self.assertNotContains(page, "Shortage: waiting for MD")
        self.assertNotContains(page, "Shortage record")

    def test_gm_packs_card_not_duplicated(self):
        SalesManagerStock.objects.create(officer=self.gm,
                                         material="maize",
                                         pack_size_kg=10, packs=12)
        SalesManagerStock.objects.create(officer=self.gm,
                                         material="wheat",
                                         pack_size_kg=10, packs=3)
        balances = self.custody("gm1")["balances"]
        packs_rows = [b for b in balances if b["unit"] == "packs"
                      and b.get("scope") != "location"]
        self.assertEqual(
            sorted((b["key"], b["material"], b["total"])
                   for b in packs_rows),
            [("packs_in_hand", "maize", 12),
             ("packs_in_hand", "wheat", 3)], balances)
        self.assertNotIn("goods_maize", [b["key"] for b in balances])
        maize = [b for b in packs_rows if b["material"] == "maize"][0]
        self.assertEqual(maize["alias_keys"], ["goods_maize"])
        r = self.get("gm1", "/api/v1/dashboards/general-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        keys = [c["key"] for c in figures["dashboard_cards"]]
        self.assertEqual(len(keys), len(set(keys)), keys)
        self.assertEqual(keys.count("company_packs"), 1)
        dash_packs = [b for b in figures["balances"]
                      if b["unit"] == "packs"
                      and b.get("scope") != "location"]
        self.assertEqual(len(dash_packs), 2, dash_packs)


class FullChainSimulationTests(Base):
    """Distinct figures end to end; step table printed."""

    def setUp(self):
        super().setUp()
        self.steps = []

    def step(self, name, **values):
        self.steps.append((name, values))
        print(f"STEP {name}: " + ", ".join(
            f"{k}={v}" for k, v in values.items()))

    def bal(self, who, key, material="maize"):
        row = self.balance(who, key, material)
        self.assertBalanceShape(row)
        return row

    def assert_bal(self, who, key, available, pending, unit,
                   material="maize"):
        row = self.bal(who, key, material)
        self.assertEqual(row["unit"], unit, row)
        self.assertEqual(D(row["available"]), D(available), row)
        self.assertEqual(D(row["pending"]), D(pending), row)
        self.assertEqual(D(row["total"]),
                         D(available) + D(pending), row)
        return row

    def owed(self):
        r = self.get("md1", "/api/v1/money/summary/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["owed_to_company"]

    def test_full_chain_distinct_figures(self):
        # 1. Procurement: 41 maize bags in.
        r = self.post("raw1", "/api/v1/raw-receipts/",
                      {"material_type": "maize",
                       "supplier": "Supplier A", "num_bags": 41})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["unit"], "bags")
        self.assertEqual(r.json()["data"]["quantity_label"], "41 bags")
        self.assert_bal("raw1", "raw_store_bags", 41, 0, "bags")
        self.step("procurement", raw_maize_bags=41)

        # 2. Cleaning: issue 23, return 9 partial then 14 final.
        r = self.post("raw1", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": "Abdullahi",
                       "issued_bags": 23})
        self.assertEqual(r.status_code, 201, r.content)
        jid = r.json()["data"]["id"]
        self.assert_bal("raw1", "raw_store_bags", 18, 0, "bags")
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 9, "return_type": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assert_bal("raw1", "clean_store_bags", 9, 0, "bags")
        r = self.post("raw1", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 14, "return_type": "final"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assert_bal("raw1", "clean_store_bags", 23, 0, "bags")
        self.step("cleaning", raw=18, clean=23, with_cleaners=0)

        # 3. Production handover 17 bags: Pending with sender,
        # Waiting for receiver; part-accept 11, then 6.
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 17,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        self.assert_bal("raw1", "clean_store_bags", 6, 17, "bags")
        det = self.get("prod1",
                       f"/api/v1/production-handovers/{hid}/")
        out = det.json()["data"]
        self.assertEqual((out["status_label"], out["unit"],
                          out["quantity_label"], out["needs_action"]),
                         ("Waiting for your decision", "bags",
                          "17 bags", True))
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 11, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("raw1", "clean_store_bags", 6, 6, "bags")
        self.assert_bal("prod1", "clean_bags_in_hand", 11, 0, "bags")
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 6, "entry_type": "full"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("raw1", "clean_store_bags", 6, 0, "bags")
        self.assert_bal("prod1", "clean_bags_in_hand", 17, 0, "bags")
        self.step("to_production", clean_store=6, production_bags=17)

        # 4. Milling 13 bags -> 1079 kg flour; packaging 101 packs.
        r = self.post("prod1", "/api/v1/milling-records/",
                      {"material": "maize", "bags_used": 13,
                       "powder_kg": "1079"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["unit"], "bags")
        self.assertEqual(D(r.json()["data"]["flour_kg"]), D(1079))
        self.assert_bal("prod1", "clean_bags_in_hand", 4, 0, "bags")
        self.assert_bal("prod1", "milled_flour", 1079, 0, "kg")
        r = self.post("prod1", "/api/v1/packaging-records/",
                      {"material": "maize", "packs": 101,
                       "pack_size_kg": "10"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["unit"], "packs")
        self.assert_bal("prod1", "milled_flour", 69, 0, "kg")
        self.assert_bal("prod1", "packs_in_hand", 101, 0, "packs")
        self.step("milling_packaging", prod_bags=4, flour_kg=69,
                  prod_packs=101)

        # 5. Finished handover 89 packs: part 71, then 18.
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 89, "recipient": self.fin.pk})
        fid = r.json()["data"]["id"]
        self.assert_bal("prod1", "packs_in_hand", 12, 89, "packs")
        r = self.post("fin1", f"/api/v1/finished-handovers/{fid}/accept/",
                      {"received_packs": 71, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("prod1", "packs_in_hand", 12, 18, "packs")
        self.assert_bal("fin1", "finished_store_packs", 71, 0, "packs")
        r = self.post("fin1", f"/api/v1/finished-handovers/{fid}/accept/",
                      {"received_packs": 18, "entry_type": "full"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("fin1", "finished_store_packs", 89, 0, "packs")
        self.step("to_finished", prod_packs=12, finished_packs=89)

        # 6. Finished -> SM 37 packs, GM 19 packs, warehouse 23.
        self._call("put", "md1", "/api/v1/warehouse-prices/",
                   {"maize_price": "8200", "wheat_price": "8700"})
        r = self.post("md1", "/api/v1/warehouses/",
                      {"name": "Kano depot", "state": "Kano"})
        _wh_id = r.json()["data"]["id"]
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 37, "recipient": self.sm.pk})
        sid = r.json()["data"]["id"]
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 19, "recipient": self.gm.pk})
        gid = r.json()["data"]["id"]
        r = self.post("fin1", "/api/v1/warehouse-deliveries/",
                      {"warehouse_id": _wh_id,
                       "warehouse_name": "Kano depot", "state": "Kano",
                       "delivery_name": "Supply", "supply_to": "Receiver",
                       "supply_to_phone": "0800", "driver_name": "Driver",
                       "driver_phone": "0801", "quantity": 23,
                       "material": "maize"})
        self.assertEqual(r.status_code, 201, r.content)
        wid = r.json()["data"]["id"]
        fin = self.bal("fin1", "finished_store_packs")
        self.assertEqual(D(fin["available"]), D(10), fin)
        self.assertEqual(D(fin["pending"]), D(79), fin)
        self.post("sm1", f"/api/v1/sales-handovers/{sid}/accept/",
                  {"received_packs": 37, "entry_type": "full"})
        self.post("gm1", f"/api/v1/sales-handovers/{gid}/accept/",
                  {"received_packs": 19, "entry_type": "full"})
        r = self.post("gm1", f"/api/v1/warehouse-deliveries/{wid}/verify/",
                      {"received_quantity": 23, "entry_type": "full"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("fin1", "finished_store_packs", 10, 0, "packs")
        self.assert_bal("sm1", "packs_in_hand", 37, 0, "packs")
        self.assert_bal("gm1", "packs_in_hand", 19, 0, "packs")
        self.step("distribution", finished=10, sm_packs=37, gm_packs=19,
                  warehouse_packs=23, warehouse_owed=188600)

        # 7. SM team: give 13, team sells 9 returns 2 (2 left).
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": "Team One", "channel": "promoter",
                       "phone": "080"})
        member_id = r.json()["data"]["id"]
        r = self.post("sm1", "/api/v1/distributions/",
                      {"sales_person_id": member_id,
                       "material_type": "maize", "qty_given": 13})
        self.assertEqual(r.status_code, 201, r.content)
        dist_id = r.json()["data"]["id"]
        self.assert_bal("sm1", "packs_in_hand", 24, 0, "packs")
        r = self.post("sm1", "/api/v1/team-sales/",
                      {"member_id": member_id, "material": "maize",
                       "distribution_id": dist_id, "qty_sold": 9,
                       "qty_returned": 2, "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assert_bal("sm1", "packs_in_hand", 26, 0, "packs")
        r = self.get("sm1", f"/api/v1/team-members/{member_id}/goods/")
        self.assertEqual(r.json()["data"]["goods_in_hand"]["maize"], 2)
        self.step("team", sm_packs=26, team_packs=2,
                  team_expected_money=72900)

        # 8. SM own sale 11 packs (gross 99000, expected 89100);
        # GM direct sale 7 packs, 40000 paid of 52500.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {"material": "maize", "packs": 11,
                       "customer_name": "Adaeze Okafor",
                       "customer_phone": "0803"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["unit"], "packs")
        self.assert_bal("sm1", "packs_in_hand", 15, 0, "packs")
        r = self.post("gm1", "/api/v1/direct-sales/",
                      {"material_type": "maize", "qty_sold": 7,
                       "buyer_name": "Direct Buyer",
                       "amount_paid": "40000",
                       "payment_method": "cash",
                       "payment_status": "partial"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assert_bal("gm1", "packs_in_hand", 12, 0, "packs")
        gm_totals = self.custody("gm1")["totals"]
        self.assertEqual(D(gm_totals["direct_not_yet_sent_to_md"]),
                         D(40000))
        self.step("sales", sm_packs=15, sm_sold_expected=162000,
                  gm_packs=12, direct_in_hand=40000,
                  direct_customer_unpaid=12500)

        # 9. Warehouse result: 82000 paid = 10 packs sold,
        # 13 packs / 106600 still owed.
        r = self.post("gm1", "/api/v1/warehouse-results/",
                      {"warehouse_name": "Kano depot",
                       "material": "maize", "amount_paid": "82000",
                       "payment_type": "auto", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        owed = self.owed()
        self.assertEqual(D(owed["components"]["warehouses"]), D(106600))
        self.step("warehouse_result", paid=82000, packs_sold=10,
                  packs_left=13, owed=106600)

        # 10. Bran: 29 bags in, collect 17, GM confirms 34000 paid.
        r = self.post("raw1", "/api/v1/bran/receipts/",
                      {"material_type": "maize", "qty_sacks": 29})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assert_bal("raw1", "bran_bags", 29, 0, "bags")
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Bran Buyer",
                       "customer_phone": "0800", "bags": 17})
        cid = r.json()["data"]["id"]
        self.assert_bal("raw1", "bran_bags", 12, 17, "bags")
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"confirmed_bags": 17, "entry_type": "full",
                       "amount_paid": "34000", "total_amount": "34000",
                       "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assert_bal("raw1", "bran_bags", 12, 0, "bags")
        gm_totals = self.custody("gm1")["totals"]
        self.assertEqual(D(gm_totals["bran_money_available"]), D(34000))
        self.step("bran", bran_bags_left=12, bran_money_gm=34000)

        # Owed now: SM 162000 sold + 17 unsold packs x8100=137700
        # => 299700; warehouse 106600; GM 40000+34000=74000.
        owed = self.owed()
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D(299700), owed)
        self.assertEqual(D(owed["components"]["warehouses"]), D(106600))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D(74000), owed)
        self.assertEqual(D(owed["owed_total"]), D(480300), owed)
        self.step("owed_before_money", sm=299700, warehouse=106600,
                  gm=74000, total=480300)

        # 11. Money SM -> GM 100000, GM confirms.
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "100000"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        det = self.get("gm1", f"/api/v1/money-handovers/{mid}/")
        out = det.json()["data"]
        self.assertEqual((out["status_label"], out["unit"],
                          out["needs_action"]),
                         ("Waiting for your decision", "naira", True))
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                      {"amount": "100000", "entry_type": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        sm_totals = self.custody("sm1")["totals"]
        self.assertEqual(D(sm_totals["cash_to_send"]), D(62000))
        gm_totals = self.custody("gm1")["totals"]
        self.assertEqual(D(gm_totals["manager_not_yet_sent_to_md"]),
                         D(100000))
        owed = self.owed()
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D(199700), owed)
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D(174000), owed)
        self.assertEqual(D(owed["owed_total"]), D(480300), owed)
        self.step("sm_money_to_gm", sm_cash_to_send=62000,
                  gm_manager_money=100000, owed_total=480300)

        # 12. GM -> MD by source: direct 40000, manager 60000,
        # bran 34000. Pending separate; GM available left 40000.
        sends = {}
        for amount, source in (("40000", "direct_sales"),
                               ("60000", "sales_manager_money"),
                               ("34000", "bran_money")):
            r = self.post("gm1", "/api/v1/money-handovers/",
                          {"method": "transfer", "amount": amount,
                           "source": source})
            self.assertEqual(r.status_code, 201, r.content)
            sends[source] = r.json()["data"]["id"]
        gm_totals = self.custody("gm1")["totals"]
        sources = {s["key"]: s
                   for s in gm_totals["send_to_md_sources"]}
        self.assertEqual(D(sources["direct_sales"]["available"]), D(0))
        self.assertEqual(D(sources["direct_sales"]["pending"]), D(40000))
        self.assertEqual(
            D(sources["sales_manager_money"]["available"]), D(40000))
        self.assertEqual(
            D(sources["sales_manager_money"]["pending"]), D(60000))
        self.assertEqual(D(sources["bran_money"]["available"]), D(0))
        self.assertEqual(D(sources["bran_money"]["pending"]), D(34000))
        self.assertEqual(D(gm_totals["money_available"]), D(40000))
        self.assertEqual(D(gm_totals["money_pending"]), D(134000))
        owed = self.owed()
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D(40000), owed)
        self.assertEqual(D(owed["gm_to_md_pending"]), D(134000), owed)
        self.assertEqual(D(owed["owed_total"]), D(346300), owed)
        self.step("gm_to_md_sent", gm_available=40000,
                  gm_pending=134000, owed_total=346300)

        # 13. MD confirms direct + bran, then manager.
        for source, amount in (("direct_sales", "40000"),
                               ("bran_money", "34000")):
            r = self.post(
                "md1",
                f"/api/v1/money-handovers/{sends[source]}/receipts/",
                {"amount": amount, "entry_type": "full"})
            self.assertEqual(r.status_code, 201, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D(60000), owed)
        r = self.post(
            "md1",
            f"/api/v1/money-handovers/{sends['sales_manager_money']}"
            "/receipts/",
            {"amount": "60000", "entry_type": "full"})
        self.assertEqual(r.status_code, 201, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["gm_to_md_pending"]), D(0), owed)
        self.assertEqual(D(owed["owed_total"]), D(346300), owed)
        md_totals = self.custody("md1")["totals"]
        self.assertEqual(D(md_totals["cash_received_by_md"]), D(134000))
        self.step("md_confirmed", md_received=134000, gm_pending=0,
                  gm_available=40000, owed_total=346300)

        # 14. Dashboard = detail, company packs once:
        # prod 12 + finished 10 + SM 15 + team 2 + GM 12 = 51.
        r = self.get("gm1", "/api/v1/dashboards/general-manager/")
        figures = r.json()["data"]["figures"]
        self.assertEqual(D(figures["cards"]["company_packs"]["value"]),
                         D(51), figures["cards"]["company_packs"])
        self.assertEqual(D(figures["cards"]["company_packs"]["maize"]),
                         D(51))
        self.assertEqual(D(figures["cards"]["company_packs"]["wheat"]),
                         D(0))
        self.assertEqual(figures["cards"]["company_packs"]["unit"],
                         "packs")
        keys = [c["key"] for c in figures["dashboard_cards"]]
        self.assertEqual(keys.count("company_packs"), 1)
        self.assertEqual(
            D(figures["owed_to_company"]["owed_total"]), D(346300))
        self.assertEqual(D(figures["totals"]["money_available"]),
                         D(40000))
        gm_packs = [b for b in figures["balances"]
                    if b["key"] == "packs_in_hand"
                    and b["material"] == "maize"
                    and b.get("scope") != "location"]
        self.assertEqual(len(gm_packs), 1, gm_packs)
        self.assertEqual(gm_packs[0]["total"], 12)
        r = self.get("md1", "/api/v1/dashboards/md/")
        md_fig = r.json()["data"]["figures"]
        self.assertEqual(D(md_fig["cards"]["company_packs"]["value"]),
                         D(51))
        self.assertEqual(D(md_fig["owed_to_company"]["owed_total"]),
                         D(346300))
        # Final stock sweep, nothing negative, units right.
        self.assert_bal("raw1", "raw_store_bags", 18, 0, "bags")
        self.assert_bal("raw1", "clean_store_bags", 6, 0, "bags")
        self.assert_bal("prod1", "clean_bags_in_hand", 4, 0, "bags")
        self.assert_bal("prod1", "milled_flour", 69, 0, "kg")
        self.assert_bal("prod1", "packs_in_hand", 12, 0, "packs")
        self.assert_bal("fin1", "finished_store_packs", 10, 0, "packs")
        self.assert_bal("sm1", "packs_in_hand", 15, 0, "packs")
        self.assert_bal("gm1", "packs_in_hand", 12, 0, "packs")
        self.assert_bal("raw1", "bran_bags", 12, 0, "bags")
        for who in ("md1", "gm1", "raw1", "prod1", "fin1", "sm1"):
            for row in self.custody(who)["balances"]:
                if row["available"] is not None:
                    self.assertGreaterEqual(
                        D(row["available"]), D(0), (who, row))
        self.step("final", raw=18, clean=6, prod_bags=4, flour_kg=69,
                  prod_packs=12, finished=10, sm=15, team=2, gm=12,
                  warehouse=13, bran_bags=12, company_packs=51,
                  owed_total=346300)
        print("STEP TABLE COMPLETE", len(self.steps), "steps")
