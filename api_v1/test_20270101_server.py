"""Sarah 2027-01-01 server corrections.

1. GM owed = direct + manager money Available in the current GM's
   hands only (custody cards = dashboard aggregate = owed GM part),
   however large gross/customer-unpaid/legacy history is.
2. Labour/cleaner (and every cost/price) set and edited
   independently; POST/PUT/PATCH all accepted (no "Use POST").
3. Warehouse result Full/Partial derived from money vs amount owed
   for the material; "auto" accepted.
4. Add staff / assign role: exact role names and codes, vacant
   only, never MD, no-role works, MD assigns directly with no
   count-to-GM step (even with no GM).
"""
import json
from decimal import Decimal

from django.test import Client
from django.urls import reverse

from accounts.models import User
from bag_stock.models import SalesManagerStock
from commerce.models import ReportedSale
from finished_store.models import WarehouseDelivery
from production.models import BrandSale
from sales.models import DirectSalePayment

from .test_corrections_20261229 import Base, TODAY
from .test_custody_batch import PW

D = lambda v: Decimal(str(v))


class GmOwedCustodyTests(Base):
    def seed_sarah(self):
        # GM in hand: Direct Maize 53,990 + Direct Wheat 12 +
        # Manager Maize 9 = 59,011. Gross/customer unpaid huge.
        DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=99999,
            unit_price=Decimal("8000"),
            total_sale_value=Decimal("800000000"),
            amount_received_cash=Decimal("53990"),
            balance=Decimal("799946010"), buyer_name="Gate",
            recorded_by=self.gm)
        DirectSalePayment.objects.create(
            date=TODAY, material_type="wheat", qty_sold=9999,
            unit_price=Decimal("8000"),
            total_sale_value=Decimal("80000000"),
            amount_received_cash=Decimal("12"),
            balance=Decimal("79999988"), buyer_name="Gate 2",
            recorded_by=self.gm)
        # Huge legacy direct record NOT in the current GM's hands
        # (recorded under another account): gross history must not
        # inflate what this GM owes.
        DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", qty_sold=99999,
            unit_price=Decimal("8000"),
            total_sale_value=Decimal("900000000"),
            amount_received_cash=Decimal("695644550"),
            balance=Decimal("204355450"), buyer_name="Legacy",
            recorded_by=self.md)
        # Unsold GM packs are never GM debt; bran money in the
        # GM's hand IS part of GM owed (Sarah 2027-01-01b).
        SalesManagerStock.objects.create(
            officer=self.gm, material="maize", pack_size_kg=10,
            packs=100)
        BrandSale.objects.create(
            date=TODAY, material_type="maize", qty_sacks=2,
            buyer_name="Bran Buyer", price_per_sack=Decimal("2500"),
            total_amount=Decimal("5000"),
            amount_cash=Decimal("5000"), payment_method="cash",
            recorded_by=self.gm)
        # Manager money 9: SM sold (expected 9), GM confirmed it.
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=1,
            unit_price=Decimal("10"), total=Decimal("10"),
            expected_company_amount=Decimal("9"),
            commission_amount=Decimal("1"), recorded_by=self.sm,
            buyer="Adaeze", amount_paid=Decimal("0"))
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "9"})
        self.assertEqual(r.status_code, 201, r.content)
        mid = r.json()["data"]["id"]
        r = self.post("gm1", f"/api/v1/money-handovers/{mid}/confirm/",
                      {"amount": "9"})
        self.assertEqual(r.status_code, 200, r.content)

    def owed(self):
        r = self.get("md1", "/api/v1/money/summary/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["figures"]["owed_to_company"]

    def test_dashboard_owed_cards_agree_despite_huge_history(self):
        self.seed_sarah()
        custody = self.custody("gm1")
        cards = {(b["key"], b["material"]): b
                 for b in custody["balances"]}
        self.assertEqual(D(cards[("direct_sales_maize", "maize")]
                           ["available"]), D("53990"))
        self.assertEqual(D(cards[("direct_sales_wheat", "wheat")]
                           ["available"]), D("12"))
        self.assertEqual(D(cards[("manager_money_maize", "maize")]
                           ["available"]), D("9"))
        card_total = D("53990") + D("12") + D("9") + D("5000")
        totals = custody["totals"]
        self.assertEqual(D(totals["owes_company"]), card_total)
        self.assertEqual(D(totals["cash_to_send"]), card_total)
        self.assertEqual(D(totals["money_available"]), card_total)
        self.assertEqual(D(totals["direct_not_yet_sent_to_md"]),
                         D("54002"))
        self.assertEqual(D(totals["manager_not_yet_sent_to_md"]),
                         D("9"))
        owed = self.owed()
        self.assertEqual(D(owed["direct_not_yet_sent_to_md"]),
                         D("54002"))
        self.assertEqual(D(owed["manager_not_yet_sent_to_md"]), D("9"))
        self.assertEqual(D(owed["components"]["general_manager"]),
                         card_total)
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        # GM home/dashboard aggregate is the same figure.
        r = self.get("gm1", "/api/v1/dashboards/general-manager/")
        self.assertEqual(r.status_code, 200, r.content)
        figures = r.json()["data"]["figures"]
        self.assertEqual(
            D(figures["owed_to_company"]["components"]
              ["general_manager"]), card_total)
        self.assertEqual(D(figures["totals"]["owes_company"]),
                         card_total)
        self.assertEqual(D(figures["totals"]["cash_to_send"]),
                         card_total)
        self.assertEqual(
            D(figures["cards"]["owed_with_general_manager"]
              ["value"]), card_total)
        # Financial Performance owed card: same single source.
        for month in ("current", "all"):
            r = self.get(
                "md1",
                f"/api/v1/financial-performance/?month={month}")
            self.assertEqual(r.status_code, 200, r.content)
            fp = r.json()["data"]
            self.assertEqual(
                D(fp["owed_to_company"]["components"]
                  ["general_manager"]), card_total, month)
            self.assertEqual(
                D(fp["owed_by_source"]["general_manager"]),
                card_total, month)
            self.assertEqual(D(fp["owed_total"]),
                             D(owed["owed_total"]), month)
            self.assertEqual(D(fp["money_still_owed"]),
                             D(owed["owed_total"]), month)

    def test_pending_separate_confirmed_deducted_once(self):
        self.seed_sarah()
        r = self.post("gm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "40000",
                       "source": "direct_sales"})
        self.assertEqual(r.status_code, 201, r.content)
        send_id = r.json()["data"]["id"]
        owed = self.owed()
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("19011"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("40000"))
        self.assertEqual(D(self.custody("gm1")["totals"]
                           ["owes_company"]), D("19011"))
        r = self.post("md1",
                      f"/api/v1/money-handovers/{send_id}/confirm/",
                      {"amount": "40000"})
        self.assertEqual(r.status_code, 200, r.content)
        owed = self.owed()
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("19011"))
        self.assertEqual(D(owed["gm_to_md_pending"]), D("0"))
        self.assertEqual(D(owed["gm_to_md_confirmed"]), D("40000"))


class CostPriceIndependentTests(Base):
    def call(self, method, who, path, body=None):
        return getattr(self.client, method)(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def cost_rates(self):
        r = self.get("md1", "/api/v1/cost-rates/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]

    def test_labour_then_cleaner_independently_all_methods(self):
        # Labour alone first (cleaner not set yet): must save.
        r = self.call("post", "md1", "/api/v1/labour/rates/",
                      {"labour_per_bag": "100"})
        self.assertIn(r.status_code, (200, 201), r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("100"))
        self.assertIsNone(rates["cleaner_per_bag"])
        # Cleaner alone next, via PUT (edit): labour untouched.
        r = self.call("put", "md1", "/api/v1/labour/rates/",
                      {"cleaner_per_bag": "40"})
        self.assertIn(r.status_code, (200, 201), r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("100"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("40"))
        # Edit labour alone via PATCH: cleaner untouched.
        r = self.call("patch", "md1", "/api/v1/labour/rates/",
                      {"labour_per_bag": "120"})
        self.assertIn(r.status_code, (200, 201), r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("120"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("40"))
        # Bill alone via cost-rates POST; then sack alone via PUT;
        # then cleaner alone via cost-rates PATCH.
        r = self.call("post", "md1", "/api/v1/cost-rates/",
                      {"bill_per_bag": "25"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("put", "md1", "/api/v1/cost-rates/",
                      {"empty_sack_cost_per_pack": "300"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("patch", "md1", "/api/v1/cost-rates/",
                      {"cleaner_per_bag": "45"})
        self.assertIn(r.status_code, (200, 201), r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("120"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("45"))
        self.assertEqual(D(rates["bill_per_bag"]), D("25"))
        self.assertEqual(D(rates["empty_sack_cost_per_pack"]),
                         D("300"))

    def test_each_price_set_and_edited_independently(self):
        # Warehouse maize alone (POST), wheat alone (PUT edit),
        # maize edited alone (PATCH): wheat untouched.
        r = self.call("post", "md1", "/api/v1/warehouse-prices/",
                      {"maize_price": "8000"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("put", "md1", "/api/v1/warehouse-prices/",
                      {"wheat_price": "8500"})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("patch", "md1", "/api/v1/warehouse-prices/",
                      {"maize_price": "8100"})
        self.assertIn(r.status_code, (200, 201), r.content)
        prices = r.json()["data"]["prices"]
        self.assertEqual(D(prices["maize"]["price_per_10kg_pack"]),
                         D("8100"))
        self.assertEqual(D(prices["wheat"]["price_per_10kg_pack"]),
                         D("8500"))
        # Sales Manager / company prices: set one, edit it with
        # PUT/PATCH (no "Use POST"), other prices untouched.
        r = self.call("post", "md1", "/api/v1/prices/",
                      {"channel": "sales_manager",
                       "material_type": "maize",
                       "product_size": "10kg",
                       "price_per_unit": "9100",
                       "effective_from": str(TODAY)})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("put", "md1", "/api/v1/prices/",
                      {"channel": "Sales Manager", "material": "Maize",
                       "price": "9200", "effective_from": str(TODAY)})
        self.assertIn(r.status_code, (200, 201), r.content)
        r = self.call("patch", "md1", "/api/v1/prices/",
                      {"channel": "company", "material": "wheat",
                       "price_per_pack": "8300",
                       "effective_from": str(TODAY)})
        self.assertIn(r.status_code, (200, 201), r.content)
        from pricing.models import PriceConfig
        self.assertEqual(
            PriceConfig.get_active_price(
                "sales_manager", "maize", "10kg", TODAY),
            Decimal("9200"))
        self.assertEqual(
            PriceConfig.get_active_price(
                "company", "wheat", "10kg", TODAY),
            Decimal("8300"))
        self.assertEqual(
            PriceConfig.get_active_price(
                "company", "maize", "10kg", TODAY),
            Decimal("7500"))

    def web_client(self):
        c = Client()
        r = c.post(reverse("login"),
                   {"username": "md1", "password": PW})
        self.assertEqual(r.status_code, 302, r.content)
        return c

    def test_website_costs_and_prices_independent(self):
        c = self.web_client()
        # Labour page: save labour alone, then cleaner alone.
        r = c.post(reverse("operations:labour"),
                   {"action": "rates", "labour_per_bag": "100"})
        self.assertEqual(r.status_code, 302, r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("100"))
        self.assertIsNone(rates["cleaner_per_bag"])
        r = c.post(reverse("operations:labour"),
                   {"action": "rates", "cleaner_per_bag": "40"})
        self.assertEqual(r.status_code, 302, r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("100"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("40"))
        # Website labour-cost page edits labour only.
        r = c.post(reverse("pricing:new_labour_cost"),
                   {"labour_cost_per_sack": "130",
                    "effective_from": str(TODAY)})
        self.assertEqual(r.status_code, 302, r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("130"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("40"))
        # Website cleaning-cost page edits cleaner only (one rate).
        r = c.post(reverse("pricing:new_cleaning_cost"),
                   {"cleaning_cost_per_bag": "55",
                    "effective_from": str(TODAY)})
        self.assertEqual(r.status_code, 302, r.content)
        rates = self.cost_rates()
        self.assertEqual(D(rates["labour_per_bag"]), D("130"))
        self.assertEqual(D(rates["cleaner_per_bag"]), D("55"))
        # Website price page: warehouse price set independently.
        r = c.post(reverse("pricing:new"),
                   {"channel": "warehouse", "material_type": "maize",
                    "price_per_unit": "8000",
                    "effective_from": str(TODAY)})
        self.assertEqual(r.status_code, 302, r.content)
        from pricing.models import PriceConfig
        self.assertEqual(
            PriceConfig.get_active_price(
                "warehouse", "maize", "10kg", TODAY),
            Decimal("8000"))


class WarehouseResultDerivedTests(Base):
    def seed(self):
        WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Kano Warehouse",
            state="Kano", material_type="maize", quantity=10,
            received_quantity=10, status="accepted",
            unit_price=Decimal("8000"), recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801")
        WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Kano Warehouse",
            state="Kano", material_type="wheat", quantity=5,
            received_quantity=5, status="accepted",
            unit_price=Decimal("8000"), recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801")

    def result(self, body):
        return self.post("gm1", "/api/v1/warehouse-results/", body)

    def test_auto_and_mismatched_labels_derived_from_money(self):
        self.seed()
        # Auto + part money = Partial (owed 80,000 for maize).
        r = self.result({"warehouse_name": "Kano Warehouse",
                         "material": "maize", "amount_paid": "24000",
                         "payment_type": "auto", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        # Label says Partial but money pays the rest in full = Full.
        r = self.result({"warehouse_name": "Kano Warehouse",
                         "material": "maize", "amount_paid": "56000",
                         "payment_type": "Partial",
                         "method": "transfer"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "full")
        # No label at all + full money for wheat = Full.
        r = self.result({"warehouse_name": "Kano Warehouse",
                         "material": "wheat", "amount_paid": "40000",
                         "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "full")

    def test_label_full_with_part_money_stored_partial(self):
        self.seed()
        r = self.result({"warehouse_name": "Kano Warehouse",
                         "material": "maize", "amount_paid": "8000",
                         "payment_type": "Full", "method": "cash"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["payment_type"], "partial")
        self.assertEqual(D(r.json()["data"]["outstanding"]),
                         D("72000"))


class StaffRoleAssignTests(Base):
    def add_staff(self, username, role_marker, **extra):
        body = {"username": username, "full_name": username.title(),
                "password": "TempPass123!"}
        if role_marker is not None:
            body["role"] = role_marker
        body.update(extra)
        return self.post("md1", "/api/v1/staff/", body)

    def vacant(self, code):
        from api_v1.models import RoleAssignment
        RoleAssignment.objects.filter(role=code).delete()
        holder = {"production": self.prod, "gm": self.gm,
                  "finished_store": self.fin, "raw_store": self.raw,
                  "sales_manager": self.sm}[code]
        holder.role = "unassigned"
        holder.store_type = None
        holder.save(update_fields=["role", "store_type"])
        return holder

    def test_exact_names_codes_vacant_only_never_md_no_role(self):
        self.vacant("production")
        r = self.add_staff("newprod", "Production Officer")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["assigned_role"],
                         "production")
        # Occupied role refused, exact name or code.
        r = self.add_staff("another", "Production Officer")
        self.assertEqual(r.status_code, 409, r.content)
        r = self.add_staff("another2", "production")
        self.assertEqual(r.status_code, 409, r.content)
        # MD never assignable, by name or code.
        for role in ("Managing Director (MD)", "md"):
            r = self.add_staff("newmd", role)
            self.assertEqual(r.status_code, 422, r.content)
        # No role works even while roles are vacant/occupied.
        for username, role in (("pool1", "No role"),
                               ("pool2", None),
                               ("pool3", "unassigned")):
            r = self.add_staff(username, role)
            self.assertEqual(r.status_code, 201, r.content)
            self.assertIsNone(r.json()["data"]["assigned_role"])
            self.assertEqual(
                User.objects.get(username=username).role,
                "unassigned")

    def test_md_assigns_existing_direct_even_with_no_gm(self):
        self.vacant("gm")
        self.vacant("production")
        r = self.add_staff("poolprod", "No role")
        self.assertEqual(r.status_code, 201, r.content)
        pool = User.objects.get(username="poolprod")
        # Direct assignment by exact name: applied at once, no
        # pending count for a GM (there is no GM).
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "assign",
                       "role": "Production Officer",
                       "staff_id": pool.pk})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["status"], "applied")
        from api_v1.role_management import holder_role
        self.assertEqual(holder_role(pool), "production")
        # Replacing an occupied role's holder keeps the counted
        # transfer flow; only vacant assignment is direct.
        r = self.add_staff("poolgm", None)
        pool2 = User.objects.get(username="poolgm")
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "assign", "role": "production",
                       "staff_id": pool2.pk})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["data"]["status"],
                         "pending_count")
        # Staff edit (PATCH) assigns a vacant role directly too.
        r = self.patch("md1", f"/api/v1/staff/{pool2.pk}/",
                       {"role": "General Manager (GM)"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(holder_role(pool2), "gm")

    def test_website_add_and_assign_exact_name_no_role(self):
        self.vacant("finished_store")
        c = Client()
        r = c.post(reverse("login"),
                   {"username": "md1", "password": PW})
        self.assertEqual(r.status_code, 302, r.content)
        # No role on the website even with a vacant role waiting.
        r = c.post(reverse("accounts:staff_register"),
                   {"full_name": "Pool Web", "username": "poolweb",
                    "role": "unassigned",
                    "password": "TempPass123!",
                    "confirm_password": "TempPass123!"})
        self.assertEqual(r.status_code, 302, r.content)
        pool = User.objects.get(username="poolweb")
        self.assertEqual(pool.role, "unassigned")
        # MD assigns the vacant role by exact name on staff edit.
        r = c.post(reverse("accounts:staff_edit", args=[pool.pk]),
                   {"full_name": "Pool Web",
                    "role": "Finished Goods Store Officer"})
        self.assertEqual(r.status_code, 302, r.content)
        from api_v1.role_management import holder_role
        self.assertEqual(holder_role(pool), "finished_store")


class AllFigureSurfacesAuditTests(GmOwedCustodyTests):
    """Every figure surface, one source: components = cards.

    Seed: GM cards 53,990 + 12 + 9 = 59,011; SM owes sold-not-sent
    1,000 + unsold packs 16,200 = 17,200; warehouse owes 80,000;
    owed total 156,211. Huge gross/customer-unpaid/legacy history
    must not move any surface.
    """

    def seed_all(self):
        self.seed_sarah()
        ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=1,
            unit_price=Decimal("1111.11"), total=Decimal("1111.11"),
            expected_company_amount=Decimal("1000"),
            commission_amount=Decimal("111.11"), recorded_by=self.sm,
            buyer="Bello", amount_paid=Decimal("0"))
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10,
            packs=2)
        WarehouseDelivery.objects.create(
            date=TODAY, warehouse_name="Kano Warehouse",
            state="Kano", material_type="maize", quantity=10,
            received_quantity=10, status="accepted",
            unit_price=Decimal("8000"), recorded_by=self.fin,
            driver_name="Driver", driver_phone="0800",
            supply_to="Receiver", supply_to_phone="0801")

    def figures(self, who, path):
        r = self.get(who, path)
        self.assertEqual(r.status_code, 200, (path, r.content))
        return r.json()["data"]

    def assert_owed(self, owed, where):
        self.assertEqual(D(owed["components"]["general_manager"]),
                         D("59011"), where)
        self.assertEqual(D(owed["components"]["sales_managers"]),
                         D("17200"), where)
        self.assertEqual(D(owed["components"]["warehouses"]),
                         D("80000"), where)
        self.assertEqual(
            D(owed["components"]["general_manager"])
            + D(owed["components"]["sales_managers"])
            + D(owed["components"]["warehouses"]),
            D(owed["owed_total"]), where)
        self.assertEqual(D(owed["owed_total"]), D("156211"), where)

    def test_every_surface_agrees(self):
        self.seed_all()
        # GM hero/cards/totals (custody = dashboard = home).
        for where, payload in (
                ("gm custody", self.custody("gm1")),
                ("gm dashboard", self.figures(
                    "gm1", "/api/v1/dashboards/general-manager/")
                    ["figures"]),
                ("gm home", self.figures("gm1", "/api/v1/home/")
                    ["figures"])):
            totals = payload["totals"]
            self.assertEqual(D(totals["owes_company"]), D("59011"),
                             where)
            self.assertEqual(D(totals["cash_to_send"]), D("59011"),
                             where)
            self.assertEqual(D(totals["money_available"]),
                             D("59011"), where)
            cards = {(b["key"], b["material"]): b
                     for b in payload["balances"]}
            self.assertEqual(
                D(cards[("direct_sales_maize", "maize")]["available"])
                + D(cards[("direct_sales_wheat", "wheat")]
                    ["available"])
                + D(cards[("manager_money_maize", "maize")]
                    ["available"])
                + D(cards[("manager_money_wheat", "wheat")]
                    ["available"]),
                D("54011"), where)
        # Owed page / MD Money / oversight / MD+GM dashboards.
        self.assert_owed(self.owed(), "money summary")
        md_dash = self.figures("md1", "/api/v1/dashboards/md/")
        self.assert_owed(md_dash["figures"]["owed_to_company"],
                         "md dashboard")
        self.assert_owed(md_dash["owed_to_company"],
                         "md dashboard flat")
        self.assertEqual(
            D(md_dash["figures"]["cards"]
              ["owed_with_general_manager"]["value"]), D("59011"))
        self.assertEqual(
            D(md_dash["figures"]["cards"]["owed_to_company"]["value"]),
            D("156211"))
        gm_dash = self.figures(
            "gm1", "/api/v1/dashboards/general-manager/")
        self.assert_owed(gm_dash["figures"]["owed_to_company"],
                         "gm dashboard owed")
        over = self.figures("md1", "/api/v1/oversight/")
        self.assert_owed(over["figures"]["owed_to_company"],
                         "oversight")
        # MD Money cards: direct = GM direct cards; manager = SM
        # sold-not-sent 1,000 + GM manager 9; total = direct+manager.
        md_custody = self.custody("md1")
        rows = {(b["key"], b["material"]): b
                for b in md_custody["balances"]}
        self.assertEqual(
            D(rows[("direct_sales_maize", "maize")]["total"])
            + D(rows[("direct_sales_wheat", "wheat")]["total"]),
            D("54002"))
        self.assertEqual(
            D(rows[("manager_sales_maize", "maize")]["total"])
            + D(rows[("manager_sales_wheat", "wheat")]["total"]),
            D("1009"))
        self.assertEqual(
            D(rows[("total_sales_maize", "maize")]["total"])
            + D(rows[("total_sales_wheat", "wheat")]["total"]),
            D("55011"))
        self.assertEqual(
            D(md_custody["totals"]["direct_sales_money"]),
            D("54002"))
        self.assertEqual(
            D(md_custody["totals"]["sales_managers_money"]),
            D("1009"))
        # Report summary owing: today, all, custom ending today.
        for period in ("daily", "all",
                       f"custom&start={TODAY}&end={TODAY}"):
            rep = self.figures(
                "md1", f"/api/v1/reports/?period={period}")["figures"]
            self.assert_owed(rep["owed_to_company"],
                             f"report {period}")
            self.assertEqual(D(rep["owed"]["total"]), D("156211"),
                             period)
            self.assertEqual(D(rep["owed_total"]), D("156211"),
                             period)
        # Financial Performance current + all.
        for month in ("current", "all"):
            fp = self.figures(
                "md1", f"/api/v1/financial-performance/?month={month}")
            self.assert_owed(fp["owed_to_company"], f"fp {month}")
            self.assertEqual(D(fp["owed_total"]), D("156211"), month)
        # SM dashboard/custody owes = owed SM component.
        sm = self.custody("sm1")
        self.assertEqual(D(sm["totals"]["owes_company"]),
                         D("17200"))
        self.assertEqual(
            D(sm["totals"]["sold_money_not_sent_to_gm"]), D("1000"))
        sm_dash = self.figures(
            "sm1", "/api/v1/dashboards/sales-manager/")["figures"]
        self.assertEqual(D(sm_dash["totals"]["owes_company"]),
                         D("17200"))
        # Liability card is unsold packs at MD price (2 x 9,000);
        # SM debt (sold-not-sent + unsold net) is owes_company.
        self.assertEqual(D(sm_dash["sm_liability"]["amount"]),
                         D("18000"))
        self.assertEqual(
            D(sm_dash["sm_figures"]["owes_company"]), D("17200"))
        # Custodian detail (MD viewing GM/SM) = their own cards.
        for staff, owes in ((self.gm, "59011"),
                            (self.sm, "17200")):
            cust = self.figures(
                "md1", f"/api/v1/oversight/custodians/{staff.pk}/")
            self.assertEqual(
                D(cust["figures"]["totals"]["owes_company"]),
                D(owes), staff.username)
        # Website owed breakdown = same source.
        from operations.website_balances import owed_breakdown
        web = owed_breakdown()
        self.assertEqual(web["general_manager"], D("59011"))
        self.assertEqual(web["sales_managers"], D("17200"))
        self.assertEqual(web["warehouses"], D("80000"))
        self.assertEqual(web["total"], D("156211"))

    def test_all_role_dashboards_internally_consistent(self):
        self.seed_all()
        for who, path in (
                ("raw1", "/api/v1/dashboards/raw-store/"),
                ("prod1", "/api/v1/dashboards/production/"),
                ("fin1", "/api/v1/dashboards/finished-store/"),
                ("sm1", "/api/v1/dashboards/sales-manager/"),
                ("gm1", "/api/v1/dashboards/general-manager/"),
                ("md1", "/api/v1/dashboards/md/")):
            figures = self.figures(who, path)["figures"]
            for row in figures["balances"]:
                if row["total"] is not None:
                    self.assertEqual(
                        D(row["available"]) + D(row["pending"]),
                        D(row["total"]), (who, row))
            for stage in figures["hero_chain"]:
                self.assertEqual(
                    D(stage["maize"]) + D(stage["wheat"]),
                    D(stage["total"]), (who, stage))
                self.assertEqual(
                    D(stage["available"]) + D(stage["pending"]),
                    D(stage["total"]), (who, stage))
            totals = figures["totals"]
            self.assertEqual(
                D(totals["bags_available"])
                + D(totals["bags_pending"]),
                D(totals["bags_total"]), who)
            self.assertEqual(
                D(totals["packs_available"])
                + D(totals["packs_pending_total"]),
                D(totals["packs_total_all"]), who)

    def test_website_pages_show_same_figures(self):
        self.seed_all()
        c = Client()
        r = c.post(reverse("login"),
                   {"username": "md1", "password": PW})
        self.assertEqual(r.status_code, 302, r.content)
        for name in ("operations:financial_performance",
                     "reports:dashboard", "reports:oversight",
                     "reports:flow", "reconciliation:dashboard"):
            r = c.get(reverse(name))
            self.assertEqual(r.status_code, 200, (name, r.content))
            body = r.content.decode()
            self.assertNotIn("695,698,561", body, name)
            self.assertNotIn("695698561", body, name)
        fp = c.get(reverse("operations:financial_performance"))
        self.assertIn("156,211", fp.content.decode())
        dash = c.get(reverse("reports:dashboard"))
        self.assertIn("59,011", dash.content.decode())
