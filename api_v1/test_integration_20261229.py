"""Integration verification 2026-12-29: exact app (1.2.0) paths and
payloads against server handlers. Every alias added in the
integration pass is covered here."""
from decimal import Decimal

from bag_stock.models import (BagPosition, FinishedStoreStock,
                              ProductionHolding, SalesManagerStock)
from production.models import BranReceipt

from .test_corrections_20261229 import TODAY, Base


class AppPathAliasTests(Base):
    def _production_handover(self, bags=10, stock=20):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=stock)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": bags,
                       "recipient": self.prod.pk})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]["id"]

    def test_app_patch_detail_edit_with_alias_payload(self):
        hid = self._production_handover()
        # Exact app edit-mode payload (screen 223 mode=edit).
        r = self.patch("raw1", f"/api/v1/production-handovers/{hid}/",
                       {"bags": "8",
                        "correct_figure": {"field": "bags",
                                           "value": "8"},
                        "proposed_fields": {"bags": "8"},
                        "reason": "Miscount"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["bags"], 8)

    def test_app_bran_patch_detail_edit_pending_gm(self):
        BranReceipt.objects.create(date=TODAY, material_type="maize",
                                   qty_sacks=20, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "080", "bags": 10})
        self.assertEqual(r.status_code, 201, r.content)
        cid = r.json()["data"]["id"]
        self.assertEqual(r.json()["data"]["status"], "pending_gm")
        r = self.patch("raw1", f"/api/v1/bran-collections/{cid}/",
                       {"bags": "9",
                        "correct_figure": {"field": "bags",
                                           "value": "9"},
                        "proposed_fields": {"bags": "9"}})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["bags"], 9)

    def test_app_reverse_reject_handover_and_bran(self):
        hid = self._production_handover()
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": 10, "entry_type": "full"})
        # App note sheet sends note + reason with the same text.
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/reverse-reject/",
                      {"note": "Wrong bags", "reason": "Wrong bags"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["reverse_status"],
                         "waiting_for_md")
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 10)
        req = self.get("md1", "/api/v1/reverse-acceptance-requests/").json()["data"][0]
        r = self.post("md1",
                      f"/api/v1/reverse-acceptance-requests/{req['id']}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 0)
        # Bran: GM confirms, then reverse-rejects via app resource path.
        BranReceipt.objects.create(date=TODAY, material_type="maize",
                                   qty_sacks=20, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "0800", "bags": 5})
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"amount_paid": "5000", "total_amount": "5000", "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("gm1",
                      f"/api/v1/bran-collections/{cid}/reverse-reject/",
                      {"note": "Customer returned bran",
                       "reason": "Customer returned bran"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["reverse_status"],
                         "waiting_for_md")
        req = self.get("md1", "/api/v1/reverse-acceptance-requests/").json()["data"][0]
        r = self.post("md1",
                      f"/api/v1/reverse-acceptance-requests/{req['id']}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get("gm1", f"/api/v1/bran-collections/{cid}/")
        self.assertEqual(r.json()["data"]["status"], "rejected")


class CorrectionAppPayloadTests(Base):
    def test_exact_app_request_decision_apply(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=10)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        self.post("prod1", f"/api/v1/production-handovers/{hid}/accept/",
                  {"received_bags": 10, "entry_type": "full"})
        # Exact app request-mode payload (screen 223 mode=request).
        r = self.post("raw1", "/api/v1/record-corrections/", {
            "resource": "production-handovers", "record_id": hid,
            "requested_change": "Bags were 8", "reason": "Miscount",
            "correct_figure": {"field": "bags", "value": "8.0"},
            "proposed_fields": {"bags": "8.0",
                                "correct_figure": "8.0"},
            "proposed": {"bags": "8.0"},
            "old_values": {"bags": "10"},
            "discussed": True, "discussed_with_other_party": True,
            "discussed_with_receiver": True,
            "other_party_id": self.prod.pk,
            "other_party_name": "Prod"})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["proposed_fields"], {"bags": "8.0"})
        self.assertTrue(data["discussed_with_other_party"])
        self.assertIn("used_onward_quantity", data)
        self.assertIn("receiver_available", data)
        self.assertIn("would_go_negative", data)
        cid = data["id"]
        r = self.post("md1",
                      f"/api/v1/record-corrections/{cid}/decision/",
                      {"decision": "approve", "note": "Agreed"})
        self.assertEqual(r.status_code, 200, r.content)
        # App apply: numeric field value vs approved "8.0" string.
        r = self.patch("raw1",
                       f"/api/v1/record-corrections/{cid}/apply/",
                       {"reason": "Miscount",
                        "proposed_fields": {"bags": "8.0"},
                        "fields": {"bags": 8}})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(ProductionHolding.objects.get(
            officer=self.prod, material="maize").bags, 8)

    def test_bran_receipts_resource_and_field_alias(self):
        receipt = BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=20,
            received_by=self.raw)
        r = self.post("raw1", "/api/v1/record-corrections/", {
            "resource": "bran/receipts", "record_id": receipt.pk,
            "requested_change": "Sacks were 18", "reason": "Recount",
            "proposed_fields": {"bags": "18",
                                "correct_figure": "18"},
            "discussed": True})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["resource"], "bran-receipts")
        self.assertEqual(r.json()["data"]["proposed_fields"],
                         {"qty_sacks": "18"})


class SalesAppPayloadTests(Base):
    def test_sm_sale_app_payload_full_part_credit_no_method(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=10)
        base = {"material": "maize", "pack_size_kg": "10", "packs": 1,
                "unit_price": "9000", "total": "9000",
                "buyer": "Adaeze", "customer_name": "Adaeze",
                "customer_phone": "080", "date": TODAY.isoformat()}
        # Full, no payment_method (app form has no method box).
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {**base, "payment_type": "full",
                       "paid_now": "9000", "amount_paid": "9000"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["customer_name"], "Adaeze")
        self.assertEqual(Decimal(str(
            r.json()["data"]["expected_total"])), Decimal("9000"))
        # Part equal to total keeps Sarah's exact message.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {**base, "payment_type": "part",
                       "paid_now": "9000", "amount_paid": "9000"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is full, not partial.", r.json()["message"])
        # Part below total, no method.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {**base, "payment_type": "part",
                       "paid_now": "4000", "amount_paid": "4000",
                       "credit_amount": "5000", "balance": "5000"})
        self.assertEqual(r.status_code, 201, r.content)
        # Credit: nothing paid now.
        r = self.post("sm1", "/api/v1/reported-sales/",
                      {**base, "payment_type": "credit",
                       "paid_now": "0", "amount_paid": "0",
                       "credit_amount": "9000", "balance": "9000"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_status"], "partial")

    def test_direct_sale_app_payload_and_price_shape(self):
        SalesManagerStock.objects.create(officer=self.gm, material="maize",
                                         pack_size_kg=10, packs=5)
        r = self.get("gm1", "/api/v1/direct-sales/price/")
        self.assertEqual(r.status_code, 200, r.content)
        prices = r.json()["data"]["prices"]
        self.assertEqual(Decimal(str(prices["maize"])), Decimal("7500"))
        r = self.post("gm1", "/api/v1/direct-sales/", {
            "material_type": "maize", "qty_sold": 2,
            "unit_price": "7500", "total_sale_value": "15000",
            "product_size": "10kg", "buyer_name": "Buyer",
            "customer_name": "Buyer", "amount_paid": "6000",
            "payment_method": "cash", "amount_received_cash": "6000",
            "payment_type": "partial", "balance": "9000",
            "credit_amount": "9000", "date": TODAY.isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(Decimal(str(data["expected_total"])),
                         Decimal("15000"))
        self.assertEqual(data["customer_name"], "Buyer")
        self.assertEqual(data["status"], "completed")

    def test_gm_source_alias_and_manager_money_balance_key(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=3)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100"})
        mid = r.json()["data"]["id"]
        self.post("gm1", f"/api/v1/money-handovers/{mid}/receipts/",
                  {"amount": "8100", "entry_type": "full"})
        # Server balance key the app now canonicalises.
        row = self.balance("gm1", "manager_money_maize", "maize")
        self.assertEqual(Decimal(str(row["available"])), Decimal("8100"))
        self.assertEqual(row["source"], "sales_manager_money")
        # Legacy app source spelling still accepted, stored canonical.
        r = self.post("gm1", "/api/v1/money-handovers/", {
            "recipient": self.md.pk, "route": "gm_to_md",
            "source": "sales_manager", "money_source": "sales_manager",
            "source_type": "sales_manager",
            "direct_sales_amount": "0", "sales_manager_amount": "1000",
            "method": "cash", "amount": "1000",
            "date": TODAY.isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["source"],
                         "sales_manager_money")


class ShortageTeamStockTests(Base):
    def test_shortage_alias_fields_handover_and_bran(self):
        BagPosition.objects.create(material="maize",
                                   location="clean_store", bags=10)
        r = self.post("raw1", "/api/v1/production-handovers/",
                      {"material": "maize", "bags": 10,
                       "recipient": self.prod.pk})
        hid = r.json()["data"]["id"]
        r = self.post("prod1",
                      f"/api/v1/production-handovers/{hid}/accept/",
                      {"received_bags": 8, "entry_type": "full",
                       "shortage_confirmed": True,
                       "shortage_quantity": 2, "missing_quantity": 2,
                       "missing_bags": 2, "reason": "Torn"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "shortage_waiting_md")
        self.assertTrue(data["shortage_confirmed"])
        self.assertEqual(data["shortage_quantity"], 2)
        self.assertEqual(data["missing_quantity"], 2)
        # Bran shortage confirm carries the same aliases.
        BranReceipt.objects.create(date=TODAY, material_type="maize",
                                   qty_sacks=20, received_by=self.raw)
        r = self.post("raw1", "/api/v1/bran/collections/",
                      {"material": "maize", "customer_name": "Buyer",
                       "customer_phone": "0800", "bags": 10})
        cid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/bran/collections/{cid}/confirm/",
                      {"confirmed_bags": 7, "entry_type": "full",
                       "shortage_confirmed": True, "reason": "Lost",
                       "amount_paid": "7000", "total_amount": "7000", "payment_status": "full",
                       "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["status"], "shortage_waiting_md")
        self.assertTrue(data["shortage_confirmed"])
        self.assertEqual(data["shortage_quantity"], 3)
        self.assertEqual(data["missing_quantity"], 3)

    def test_team_result_app_allocations_and_distribution_remaining(self):
        SalesManagerStock.objects.create(officer=self.sm, material="maize",
                                         pack_size_kg=10, packs=10)
        SalesManagerStock.objects.create(officer=self.sm, material="wheat",
                                         pack_size_kg=10, packs=10)
        r = self.post("sm1", "/api/v1/team-members/",
                      {"name": "Team One", "channel": "promoter",
                       "phone": "080"})
        member_id = r.json()["data"]["id"]
        dists = {}
        for mat, qty in (("maize", 4), ("wheat", 3)):
            r = self.post("sm1", "/api/v1/distributions/",
                          {"sales_person_id": member_id,
                           "material_type": mat, "qty_given": qty})
            self.assertEqual(r.status_code, 201, r.content)
            dists[mat] = r.json()["data"]["id"]
        # App allocation: part payment 20000 split by each
        # allocation's own due (maize 2 sold due 16200 full,
        # wheat 1 sold due 9500, part 3800).
        r = self.post("sm1",
                      f"/api/v1/distributions/{dists['maize']}/results/",
                      {"sales_person": member_id,
                       "material_type": "maize", "material": "maize",
                       "qty_sold": 2, "qty_returned": 1,
                       "amount_returned": "16200",
                       "payment_type": "full",
                       "returned_to": "sales_manager",
                       "date": TODAY.isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        r = self.post("sm1",
                      f"/api/v1/distributions/{dists['wheat']}/results/",
                      {"sales_person": member_id,
                       "material_type": "wheat", "material": "wheat",
                       "qty_sold": 1, "qty_returned": 0,
                       "amount_returned": "3800",
                       "payment_type": "part",
                       "returned_to": "sales_manager",
                       "date": TODAY.isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        # Distribution list now carries sold/returned/remaining.
        r = self.get("sm1", "/api/v1/distributions/?limit=100")
        self.assertEqual(r.status_code, 200, r.content)
        rows = {x["id"]: x for x in r.json()["data"]}
        maize = rows[dists["maize"]]
        self.assertEqual(maize["qty_sold"], 2)
        self.assertEqual(maize["qty_returned"], 1)
        self.assertEqual(Decimal(str(maize["remaining_quantity"])),
                         Decimal("1"))

    def test_stock_adjustment_one_kg_pack_size(self):
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=10)
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=1, packs=20)
        r = self.post("fin1", "/api/v1/stock-adjustments/", {
            "material": "maize", "material_type": "maize",
            "pack_size_kg": "1", "adjustment_packs": -3,
            "variance": -3, "reason": "Damaged"})
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()["data"]["id"]
        r = self.post("md1",
                      f"/api/v1/stock-adjustments/{aid}/decision/",
                      {"decision": "approve"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize", pack_size_kg=1).packs, 17)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize", pack_size_kg=10).packs, 10)

    def test_custody_stock_by_location_and_weekday_index(self):
        ProductionHolding.objects.create(officer=self.prod,
                                         material="maize", bags=6)
        custody = self.custody("raw1")
        locations = {(x["key"], x["material"]): x
                     for x in custody["stock_by_location"]}
        row = locations[("production_bags", "maize")]
        for field in ("available", "pending", "total", "material",
                      "unit"):
            self.assertIn(field, row)
        self.assertEqual(row["total"], 6)
        r = self.get("md1", "/api/v1/reports/?period=all")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        weekday = data.get("sales_by_weekday") or \
            (data.get("figures") or {}).get("sales_by_weekday") or \
            ((data.get("figures") or {}).get("charts") or {}).get(
                "sales_by_weekday")
        self.assertIsNotNone(weekday, data.keys())
        self.assertEqual([x["weekday_index"] for x in weekday],
                         list(range(7)))
        self.assertEqual(weekday[0]["weekday"], "Monday")
        for field in ("maize_amount", "wheat_amount", "total_amount"):
            self.assertIn(field, weekday[0])
