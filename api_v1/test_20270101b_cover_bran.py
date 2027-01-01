"""Sarah 2027-01-01b: vacant-role cover, no Temporary Cover card
on Notifications, bran money in the GM's hand.

1. MD assigns temporary cover for ANY role incl. a vacant GM
   (no holder) to any other existing staff; cover does the
   duties (bran confirm), balances/owed follow the cover,
   attribution names recorder + covered role, revoke/expiry end
   it. Only the MD assigns cover.
2. Website Notifications page has no Temporary Cover
   button/card for any role.
3. GM confirms bran record with customer-paid amount -> bran
   money pool in GM hand; Money in your hand = direct +
   manager + bran; owed GM part includes bran (components
   sum); Send to MD source bran/bran_money capped at bran
   Available, Pending separate, MD confirm deducts,
   part-confirm remainder returns to bran Available.
   Website parity: GM dashboard, send form Bran source, owed.
"""
from datetime import timedelta
from decimal import Decimal

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from commerce.models import MoneyHandover
from production.models import BrandSale, BranReceipt

from .models import ActAsAttribution, BranCollection, RoleAssignment
from .test_corrections_20261229 import Base, TODAY
from .test_custody_batch import PW

D = lambda v: Decimal(str(v))


class VacantCoverBranTests(Base):
    def make_gm_vacant(self):
        RoleAssignment.objects.filter(role="gm").delete()
        self.gm.role = "unassigned"
        self.gm.save(update_fields=["role"])

    def seed_bran(self, bags=2):
        BranReceipt.objects.create(
            date=TODAY, material_type="maize", qty_sacks=10,
            received_by=self.raw)
        return BranCollection.objects.create(
            material="maize", customer_name="Bran Buyer",
            customer_phone="0800", bags=bags,
            recorded_by_id=self.raw.pk)

    def owed(self):
        r = self.get("md1", "/api/v1/money/summary/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["owed_to_company"]

    def gm_totals(self, who="sm1"):
        r = self.get(who, "/api/v1/dashboards/general-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["totals"]

    def test_vacant_gm_cover_bran_send_part_confirm_revoke(self):
        self.make_gm_vacant()
        collection = self.seed_bran()
        # Only the MD assigns cover.
        r = self.post("sm1", "/api/v1/roles/cover/",
                      {"role": "gm", "cover_staff_id": self.raw.pk})
        self.assertEqual(r.status_code, 403, r.content)
        # Vacant GM covered by the Sales Manager (existing staff).
        r = self.post("md1", "/api/v1/roles/cover/", {
            "role": "gm", "cover_staff_id": self.sm.pk,
            "until": (timezone.now() + timedelta(days=2)).isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertTrue(data["vacant_role"])
        self.assertEqual(data["cover"]["covering_role"], "gm")
        self.assertIsNone(data["cover"]["for_user_id"])
        self.assertTrue(data["cover"]["vacant_role"])
        assignment_id = data["id"]
        # Cover assignment revokes old tokens; sign in again.
        self.tokens["sm1"] = self.login("sm1")
        # Cover entry/marker data.
        r = self.get("sm1", "/api/v1/cover/me/")
        self.assertTrue(r.json()["data"]["is_covering"])
        self.assertEqual(
            r.json()["data"]["cover"]["dashboard_entry"]["role"], "gm")
        # Duty in covered vacant role: confirm bran, paid 5000.
        r = self.post(
            "sm1", f"/api/v1/bran/collections/{collection.pk}/confirm/",
            {"amount_paid": "5000", "total_amount": "5000",
             "payment_status": "full", "payment_method": "cash"})
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(D(out["bran_money_available"]), D("5000"))
        self.assertEqual(out["covered_role"], "gm")
        self.assertEqual(out["acted_role"], "gm")
        self.assertEqual(out["recorded_by_name"], self.sm.full_name)
        self.assertTrue(ActAsAttribution.objects.filter(
            actor_id=self.sm.pk, acted_role="gm").exists())
        sale = BrandSale.objects.get()
        self.assertEqual(sale.recorded_by_id, self.sm.pk)
        # Money in hand + owed follow the cover (vacant GM).
        totals = self.gm_totals()
        self.assertEqual(D(totals["bran_money_available"]), D("5000"))
        self.assertEqual(D(totals["money_in_your_hand"]), D("5000"))
        self.assertEqual(D(totals["owes_company"]), D("5000"))
        sources = {s["source"]: s
                   for s in totals["send_to_md_sources"]}
        self.assertEqual(D(sources["bran_money"]["available"]),
                         D("5000"))
        self.assertEqual(sources["bran_money"]["label"], "Bran")
        owed = self.owed()
        self.assertEqual(D(owed["bran_not_yet_sent_to_md"]), D("5000"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("5000"))
        self.assertEqual(sum(D(v) for v in owed["components"].values()),
                         D(owed["owed_total"]))
        # Cap: cannot send more bran than Available.
        r = self.post("sm1", "/api/v1/money-handovers/", {
            "method": "cash", "amount": "6000", "source": "bran"})
        self.assertEqual(r.status_code, 422, r.content)
        # Send 2000 bran (alias source) -> Pending separate.
        r = self.post("sm1", "/api/v1/money-handovers/", {
            "method": "cash", "amount": "2000", "source": "bran"})
        self.assertEqual(r.status_code, 201, r.content)
        send_id = r.json()["data"]["id"]
        self.assertEqual(MoneyHandover.objects.get(pk=send_id).source,
                         "bran_money")
        totals = self.gm_totals()
        self.assertEqual(D(totals["bran_money_available"]), D("3000"))
        self.assertEqual(D(totals["bran_money_pending"]), D("2000"))
        self.assertEqual(D(totals["money_in_your_hand"]), D("3000"))
        owed = self.owed()
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("3000"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("2000"))
        # Part-confirm 500: remainder 1500 back to bran Available.
        r = self.post("md1",
                      f"/api/v1/money-handovers/{send_id}/confirm/",
                      {"amount": "500", "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(D(r.json()["data"]["returned_to_available"]),
                         D("1500"))
        totals = self.gm_totals()
        self.assertEqual(D(totals["bran_money_available"]), D("4500"))
        self.assertEqual(D(totals["bran_money_pending"]), D("0"))
        self.assertEqual(D(self.owed()["components"]
                           ["general_manager"]), D("4500"))
        # Send the rest, MD confirms full -> gone.
        r = self.post("sm1", "/api/v1/money-handovers/", {
            "method": "cash", "amount": "4500",
            "source": "bran_money"})
        self.assertEqual(r.status_code, 201, r.content)
        send_id = r.json()["data"]["id"]
        r = self.post("md1",
                      f"/api/v1/money-handovers/{send_id}/confirm/",
                      {"amount": "4500", "entry_type": "full"})
        self.assertEqual(r.status_code, 200, r.content)
        totals = self.gm_totals()
        self.assertEqual(D(totals["bran_money_available"]), D("0"))
        self.assertEqual(D(totals["money_in_your_hand"]), D("0"))
        self.assertEqual(D(self.owed()["components"]
                           ["general_manager"]), D("0"))
        # Revoke: cover ends, GM duty no longer open to SM.
        r = self.post("md1",
                      f"/api/v1/roles/cover/{assignment_id}/end/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.tokens["sm1"] = self.login("sm1")
        r = self.get("sm1", "/api/v1/cover/me/")
        self.assertFalse(r.json()["data"]["is_covering"])
        collection2 = BranCollection.objects.create(
            material="maize", customer_name="Buyer 2",
            customer_phone="0801", bags=1,
            recorded_by_id=self.raw.pk)
        r = self.post(
            "sm1", f"/api/v1/bran/collections/{collection2.pk}/confirm/",
            {"amount_paid": "100", "total_amount": "100",
             "payment_status": "full", "payment_method": "cash"})
        self.assertEqual(r.status_code, 403, r.content)
        # Expiry: assign again, backdate until, cover is gone.
        r = self.post("md1", "/api/v1/roles/cover/", {
            "role": "gm", "cover_staff_id": self.sm.pk,
            "until": (timezone.now() + timedelta(days=1)).isoformat()})
        self.assertEqual(r.status_code, 201, r.content)
        RoleAssignment.objects.filter(pk=r.json()["data"]["id"]).update(
            cover_until=timezone.now() - timedelta(minutes=1))
        self.tokens["sm1"] = self.login("sm1")
        r = self.get("sm1", "/api/v1/cover/me/")
        self.assertFalse(r.json()["data"]["is_covering"])

    def web_client(self, username):
        client = Client()
        r = client.post(reverse("login"),
                        {"username": username, "password": PW})
        self.assertIn(r.status_code, (200, 302), r.content)
        return client

    def test_website_notifications_no_cover_card_any_role(self):
        self.make_gm_vacant()
        r = self.post("md1", "/api/v1/roles/cover/",
                      {"role": "gm", "cover_staff_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        for username in ("md1", "sm1", "raw1", "fin1", "prod1"):
            page = self.web_client(username).get(
                reverse("operations:notifications"))
            self.assertEqual(page.status_code, 200, username)
            self.assertNotContains(page, "Temporary Cover")
            self.assertNotContains(page, "Assign cover")
            self.assertNotContains(page, "Covering General Manager")

    def test_website_cover_assign_vacant_and_end(self):
        self.make_gm_vacant()
        client = self.web_client("md1")
        page = client.get(reverse("accounts:staff_list"))
        self.assertContains(page, "Assign cover")
        self.assertContains(page, "General Manager (GM) (vacant)")
        r = client.post(reverse("accounts:staff_list"), {
            "action": "assign_cover", "cover_role": "gm",
            "cover_staff_id": self.sm.pk, "cover_until": "",
            "cover_reason": ""})
        self.assertEqual(r.status_code, 302, r.content)
        row = RoleAssignment.objects.get(
            role="gm", is_current=True, is_cover=True)
        self.assertEqual(row.user_id, self.sm.pk)
        self.assertIsNone(row.covers_user_id)
        page = client.get(reverse("accounts:staff_list"))
        self.assertContains(page, "Covering General Manager (GM) "
                                  "(vacant role)")
        r = client.post(reverse("accounts:staff_list"), {
            "action": "end_cover", "assignment_id": row.pk})
        self.assertEqual(r.status_code, 302, r.content)
        self.assertFalse(RoleAssignment.objects.filter(
            pk=row.pk, is_current=True).exists())

    def test_website_gm_dashboard_send_bran_and_owed(self):
        BrandSale.objects.create(
            date=TODAY, material_type="maize", qty_sacks=2,
            buyer_name="Bran Buyer", price_per_sack=Decimal("1500"),
            total_amount=Decimal("3000"),
            amount_cash=Decimal("3000"), payment_method="cash",
            recorded_by=self.gm)
        client = self.web_client("gm1")
        page = client.get("/reports/dashboard/")
        self.assertEqual(page.status_code, 200, page.content)
        self.assertContains(page, "Money in your hand")
        self.assertContains(page, "Bran")
        self.assertContains(page, "3,000")
        # Owed breakdown on the dashboard includes bran.
        self.assertContains(page, "Bran ₦3,000")
        # Send form: Bran source with available, cap enforced.
        page = client.get(reverse("sales:record_gm_remittance"))
        self.assertContains(page, 'value="bran_money"')
        self.assertContains(page, "Bran — ₦3,000 available")
        r = client.post(reverse("sales:record_gm_remittance"), {
            "source": "bran_money", "date": str(TODAY),
            "amount_cash": "9999", "amount_transfer": "0",
            "notes": ""})
        self.assertContains(r, "only have ₦3,000 Bran")
        self.assertFalse(MoneyHandover.objects.exists())
        r = client.post(reverse("sales:record_gm_remittance"), {
            "source": "bran_money", "date": str(TODAY),
            "amount_cash": "1000", "amount_transfer": "0",
            "notes": ""})
        self.assertEqual(r.status_code, 302, r.content)
        handover = MoneyHandover.objects.get()
        self.assertEqual(handover.source, "bran_money")
        self.assertEqual(handover.status, "pending")
        self.assertEqual(handover.recipient_id, self.md.pk)
        from api_v1.balances import gm_money_pools
        pool = gm_money_pools(self.gm)["bran_money"]
        self.assertEqual(D(pool["available"]), D("2000"))
        self.assertEqual(D(pool["pending"]), D("1000"))
        owed = self.owed()
        self.assertEqual(D(owed["bran_not_yet_sent_to_md"]), D("2000"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("1000"))
