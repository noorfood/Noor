"""Sarah 2026-12-30f child C: warehouse money-first results,
Call MD phone, website parity (form/help/control/month/balance)."""
from decimal import Decimal

from django.test import Client
from django.urls import reverse

from bag_stock.models import FinishedStoreStock
from finished_store.models import WarehouseDelivery

from .models import WarehousePayment
from .test_corrections_20261229 import Base
from .test_custody_batch import PW


def D(v):
    return Decimal(str(v))


class WarehouseSetup(Base):
    def setUp(self):
        super().setUp()
        r = self._call("put", "md1", "/api/v1/warehouse-prices/",
                       {"maize_price": "8500", "wheat_price": "9000"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get("md1", "/api/v1/warehouses/")
        existing = [w for w in r.json()["data"]
                    if w["name"] == "Kano Warehouse"]
        if existing:
            self.wid = existing[0]["id"]
        else:
            r = self.post("md1", "/api/v1/warehouses/",
                          {"name": "Kano Warehouse", "state": "Kano"})
            self.assertEqual(r.status_code, 201, r.content)
            self.wid = r.json()["data"]["id"]
        FinishedStoreStock.objects.update_or_create(
            material="maize", pack_size_kg=10, defaults={"packs": 500})
        r = self.post("fin1", "/api/v1/warehouse-deliveries/", {
            "warehouse_id": self.wid, "material": "maize",
            "quantity": 20, "driver_name": "Driver",
            "driver_phone": "0800", "receiver_name": "Receiver",
            "receiver_phone": "0801"})
        self.assertEqual(r.status_code, 201, r.content)
        delivery = WarehouseDelivery.objects.get(pk=r.json()["data"]["id"])
        delivery.status = "accepted"
        delivery.received_quantity = 20
        delivery.save()
        # 20 packs x 8,500 snapshot = 170,000 owed for maize.

    def account(self):
        r = self.get("gm1", "/api/v1/warehouse-accounts/")
        self.assertEqual(r.status_code, 200, r.content)
        return [a for a in r.json()["data"]["warehouses"]
                if a["warehouse_id"] == self.wid][0]

    def result(self, who="gm1", **body):
        body.setdefault("warehouse_id", self.wid)
        body.setdefault("material", "maize")
        return self.post(who, "/api/v1/warehouse-results/", body)

class WarehouseMoneyFirstTests(WarehouseSetup):
    def test_money_to_packs_exact_and_fractional(self):
        # Sarah example: 85,000 at 8,500 = 10 packs exactly.
        r = self.result(amount_paid="85000", payment_type="partial",
                        method="transfer")
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["packs_sold"]), D("10"))
        self.assertEqual(D(data["remaining_unpaid_packs"]), D("10"))
        self.assertEqual(D(data["outstanding"]), D("85000"))
        self.assertEqual(D(data["paid_total"]), D("85000"))
        # Part money gives part packs: 4,250 / 8,500 = 0.5 packs.
        r = self.result(amount_paid="4250", payment_type="partial",
                        method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["packs_sold"]), D("0.5"))
        bm = self.account()["by_material"]["maize"]
        self.assertEqual(D(bm["sold_packs"]), D("10.5"))
        self.assertEqual(D(bm["remaining_unpaid_packs"]), D("9.5"))
        self.assertEqual(D(bm["packs_with_warehouse"]), D("9.5"))
        self.assertEqual(D(bm["outstanding"]), D("80750"))
        self.assertEqual(D(bm["paid"]), D("89250"))
        # No double count: sold + unpaid + returned = received.
        self.assertEqual(
            D(bm["sold_packs"]) + D(bm["remaining_unpaid_packs"])
            + D(bm["returned_accepted"]) + D(bm["returned_pending"]),
            D(bm["received"]))

    def test_repeating_fraction_kept_exact_to_10dp(self):
        r = self.result(amount_paid="1000", payment_type="partial",
                        method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["packs_sold"]),
                         D("0.1176470588"))
        self.assertEqual(
            WarehousePayment.objects.get().sold_packs,
            Decimal("0.1176470588"))

    def test_money_capped_at_owed_for_material(self):
        r = self.result(amount_paid="170001", payment_type="partial",
                        method="cash")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("amount_paid", r.json()["fields"])
        # Maize money cannot pay wheat: nothing is owed for wheat.
        r = self.result(material="wheat", amount_paid="9000",
                        payment_type="partial", method="cash")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(WarehousePayment.objects.count(), 0)
        # Full/Partial derived from money vs owed (2027-01-01):
        # "full" label with half the money is stored Partial.
        r = self.result(amount_paid="85000", payment_type="full",
                        method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        r = self.result(amount_paid="170000", payment_type="partial",
                        method="cash")
        self.assertEqual(r.status_code, 422, r.content)
        r = self.result(amount_paid="85000", payment_type="partial",
                        method="transfer")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "full")
        self.assertEqual(D(r.json()["data"]["packs_sold"]), D("10"))
        bm = self.account()["by_material"]["maize"]
        self.assertEqual(D(bm["remaining_unpaid_packs"]), D("0"))
        self.assertEqual(D(bm["outstanding"]), D("0"))

    def test_returned_capped_by_held_after_money_packs(self):
        # Money covers 5 packs; only 15 packs are left to return.
        r = self.result(amount_paid="42500", returned_packs=16,
                        payment_type="partial", method="cash")
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("returned_packs", r.json()["fields"])
        self.assertEqual(WarehousePayment.objects.count(), 0)
        # Return 2 + full remainder: due 170,000 - 17,000 = 153,000,
        # packs sold from money = 18, unpaid packs left = 0, and the
        # pending return value stays outstanding until accepted.
        r = self.result(amount_paid="153000", returned_packs=2,
                        payment_type="full", method="transfer")
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(D(data["packs_sold"]), D("18"))
        self.assertEqual(data["return_status"], "pending")
        bm = self.account()["by_material"]["maize"]
        self.assertEqual(D(bm["remaining_unpaid_packs"]), D("0"))
        self.assertEqual(D(bm["outstanding"]), D("17000"))
        self.assertEqual(D(bm["paid"]), D("153000"))

    def test_old_packs_payload_still_accepted_money_wins(self):
        # Old payload, Full with no money: money derived from packs.
        r = self.result(packs_sold=5, payment_type="full",
                        method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["amount_paid"]), D("42500"))
        self.assertEqual(D(r.json()["data"]["packs_sold"]), D("5"))
        # Old payload, Partial money for claimed packs: packs sold
        # come from the money (21,250 / 8,500 = 2.5), rest unpaid.
        r = self.result(packs_sold=5, amount_paid="21250",
                        payment_type="partial", method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["data"]["packs_sold"]), D("2.5"))
        bm = self.account()["by_material"]["maize"]
        self.assertEqual(D(bm["sold_packs"]), D("7.5"))
        self.assertEqual(D(bm["remaining_unpaid_packs"]), D("12.5"))
        self.assertEqual(D(bm["outstanding"]), D("106250"))


class MdPhoneTests(Base):
    def test_not_set_then_md_sets_staff_see_it(self):
        me = self.get("gm1", "/api/v1/auth/me/").json()["data"]
        self.assertIsNone(me["md_phone"])
        self.assertFalse(me["md_phone_set"])
        help_data = self.get("gm1", "/api/v1/content/help/").json()["data"]
        self.assertIsNone(help_data["md_phone"])
        # Only the MD sets it.
        r = self.post("gm1", "/api/v1/md-phone/",
                      {"md_phone": "0803 123 4567"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("fin1", "/api/v1/settings/",
                      {"md_phone": "0803 123 4567"})
        self.assertEqual(r.status_code, 403, r.content)
        # The MD cannot set another person's number.
        r = self.post("md1", "/api/v1/md-phone/",
                      {"md_phone": "0803 123 4567",
                       "staff_id": self.gm.pk})
        self.assertEqual(r.status_code, 403, r.content)
        # Invalid numbers are refused cleanly.
        r = self.post("md1", "/api/v1/md-phone/", {"md_phone": "abc"})
        self.assertEqual(r.status_code, 422, r.content)
        # MD sets his own from Control (API), staff payload shows it.
        r = self._call("patch", "md1", "/api/v1/settings/",
                       {"md_phone": "+234 803 123 4567"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["md_phone"],
                         "+234 803 123 4567")
        self.assertEqual(r.json()["data"]["md_tel"],
                         "tel:+2348031234567")
        me = self.get("gm1", "/api/v1/auth/me/").json()["data"]
        self.assertEqual(me["md_phone"], "+234 803 123 4567")
        self.assertTrue(me["md_phone_set"])
        got = self.get("fin1", "/api/v1/md-phone/").json()["data"]
        self.assertEqual(got["md_phone"], "+234 803 123 4567")
        directory = self.get(
            "gm1", "/api/v1/staff/directory/").json()["data"]
        md_row = [x for x in directory if x["role"] == "md"][0]
        self.assertEqual(md_row["md_phone"], "+234 803 123 4567")
        # Clearing returns to the graceful not-set state.
        r = self.post("md1", "/api/v1/md-phone/", {"md_phone": ""})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNone(r.json()["data"]["md_phone"])


class WebsiteParityChildCTests(WarehouseSetup):
    def web_client(self, username):
        c = Client()
        r = c.post(reverse("login"),
                   {"username": username, "password": PW})
        self.assertEqual(r.status_code, 302, r.content[:500])
        return c

    def test_website_money_first_form_and_result(self):
        gm = self.web_client("gm1")
        r = gm.get(reverse("operations:warehouse_record_result"))
        self.assertContains(r, "Money paid")
        self.assertContains(r, "packs with warehouse")
        self.assertNotContains(r, "Packs sold")
        self.assertNotContains(
            r, "Returned packs stay Pending until")
        r = gm.post(reverse("operations:warehouse_record_result"), {
            "warehouse_name": "Kano Warehouse", "material": "maize",
            "amount_paid": "85000", "returned_packs": "0",
            "payment_type": "partial", "method": "transfer"})
        self.assertEqual(r.status_code, 302, r.content[:500])
        payment = WarehousePayment.objects.get()
        self.assertEqual(payment.sold_packs, Decimal("10"))
        r = gm.get(reverse("operations:warehouse_accounts"))
        self.assertContains(r, "Unpaid packs still there 10")
        self.assertContains(r, "outstanding")

    def test_website_control_phone_and_help_tel(self):
        gm = self.web_client("gm1")
        r = gm.get(reverse("operations:help"))
        self.assertContains(r, "has not set his phone number yet")
        self.assertNotContains(r, "tel:")
        md = self.web_client("md1")
        r = md.get(reverse("operations:control"))
        self.assertContains(r, "Your phone number")
        r = md.post(reverse("operations:control"), {
            "action": "md_phone", "md_phone": "0803 123 4567"})
        self.assertEqual(r.status_code, 302, r.content[:500])
        self.md.refresh_from_db()
        self.assertEqual(self.md.phone, "0803 123 4567")
        r = gm.get(reverse("operations:help"))
        self.assertContains(r, 'href="tel:08031234567"')
        self.assertContains(r, "Call MD")
        # GM cannot open Control to change it.
        r = gm.get(reverse("operations:control"))
        self.assertEqual(r.status_code, 403)
