"""Permanent single-holder roles (owner 2026-12-26)."""
import json
from datetime import date
from django.test import TestCase
from accounts.models import User
from api_v1.models import PermanentRole, RoleAssignment, RoleChangeRequest
from bag_stock.models import SalesGoodsHandover, SalesManagerStock
from commerce.models import ReportedSale
from .test_stage2_server import make_user, PW


class RoleManagementTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.new = User(username="new1", full_name="New One",
                        role="unassigned", status="active")
        from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
        h = PBKDF2PasswordHasher(); h.iterations = 1000
        self.new.password_hash = make_password(PW, hasher=h); self.new.save()
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "raw1", "prod1", "fin1", "sm1", "new1")}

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
        return self.client.get(path,
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def opening_sm(self, qty=10):
        r = self.post("md1", "/api/v1/opening-balances/",
                      {"staff_id": self.sm.pk, "balance_type": "packs",
                       "material": "maize", "quantity": qty,
                       "password": PW})
        self.assertEqual(r.status_code, 201, r.content)

    def count_body(self, req, shortage_key=None):
        lines = []
        for line in req["count_lines"]:
            counted = line["expected_quantity"]
            if shortage_key and line["balance_key"] == shortage_key \
                    and line["material"] == "maize":
                counted = max(0, counted - 2)
            lines.append({"role": line["role"],
                          "balance_key": line["balance_key"],
                          "material": line["material"],
                          "pack_size_kg": line["pack_size_kg"],
                          "counted_quantity": counted})
        return {"count_lines": lines}

    def test_roles_permanent_and_occupied_create_blocked(self):
        r = self.get("md1", "/api/v1/roles/")
        self.assertEqual(r.status_code, 200, r.content)
        roles = r.json()["data"]
        self.assertEqual(len(roles), 6)
        self.assertTrue(all(x["permanent"] and not x["can_delete"]
                            for x in roles))
        self.assertEqual(PermanentRole.objects.count(), 6)
        r = self.client.delete("/api/v1/roles/md/",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens['md1']}")
        self.assertEqual(r.status_code, 409, r.content)
        with self.assertRaises(Exception):
            PermanentRole.objects.get(code="md").delete()
        # Second holder cannot be created directly.
        r = self.post("md1", "/api/v1/staff/",
                      {"username": "sm2", "full_name": "Second SM",
                       "role": "sales_manager", "password": "TempPass123!"})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["code"], "role_occupied")

    def test_assign_blocked_until_count_recount_approve_transfer(self):
        self.opening_sm(10)
        pending = SalesGoodsHandover.objects.create(
            sent_by=self.fin, recipient=self.sm, material="maize",
            packs=3, status="pending", date=date.today(), pack_size_kg=10)
        sale = ReportedSale.objects.create(
            recorded_by=self.sm, material="maize", packs=1, date=date.today(), pack_size_kg=10, unit_price=9000, total=9000)
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "assign", "role": "sales_manager",
                       "incoming_staff_id": self.new.pk})
        self.assertEqual(r.status_code, 201, r.content)
        req = r.json()["data"]
        self.assertEqual(req["status"], "pending_count")
        # Cannot approve before count; MD cannot count (GM must).
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/approve/")
        self.assertEqual(r.status_code, 409, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req))
        self.assertEqual(r.status_code, 403, r.content)
        # GM counts with a 2-pack shortage under outgoing SM.
        r = self.post("gm1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req, shortage_key="packs_in_hand"))
        self.assertEqual(r.status_code, 200, r.content)
        req = r.json()["data"]
        self.assertEqual(req["status"], "pending_md_review")
        self.assertTrue(any(d["shortage"] == 2
                            and d["outgoing_user_id"] == self.sm.pk
                            for d in req["differences"]))
        # Still not applied before MD approval.
        self.sm.refresh_from_db(); self.assertEqual(self.sm.role,
                                                   "sales_manager")
        # MD sends back for recount, GM recounts, MD approves.
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/recount/",
                      {"note": "Count again"})
        self.assertEqual(r.json()["data"]["status"], "recount_requested")
        r = self.post("gm1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req, shortage_key="packs_in_hand"))
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "applied")
        self.sm.refresh_from_db(); self.new.refresh_from_db()
        self.assertEqual(self.sm.role, "unassigned")
        self.assertEqual(self.new.role, "sales_manager")
        # Approved counted balance (8) continues with new holder.
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.new, material="maize").packs, 8)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 0)
        # Pending work moves; old record stays under old SM.
        pending.refresh_from_db(); sale.refresh_from_db()
        self.assertEqual(pending.recipient_id, self.new.pk)
        self.assertEqual(sale.recorded_by_id, self.sm.pk)
        # Old session revoked immediately.
        r = self.get("sm1", "/api/v1/custody/me/")
        self.assertIn(r.status_code, (401, 403), r.content)
        # History shows both holders and who changed it.
        r = self.get("md1", "/api/v1/roles/history/?role=sales_manager")
        hist = r.json()["data"]
        self.assertTrue(any(h["user_id"] == self.sm.pk
                            and not h["is_current"] for h in hist))
        self.assertTrue(any(h["user_id"] == self.new.pk
                            and h["is_current"]
                            and h["changed_by_id"] == self.md.pk
                            for h in hist))
        # Report row actor keeps old name + role at record time.
        r = self.get("md1", "/api/v1/reports/?period=all")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["data"]["figures"]["factory"]["activity"][
            "reported_sales"]["rows"]
        row = [x for x in rows if x["id"] == sale.pk][0]
        self.assertEqual(row["actor"]["id"], self.sm.pk)
        self.assertEqual(row["actor"]["role"], "sales_manager")

    def test_swap_and_gm_change_counted_by_md(self):
        # Swap SM <-> GM: GM is being changed, so MD counts, GM cannot.
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "swap", "role": "sales_manager",
                       "second_role": "gm"})
        self.assertEqual(r.status_code, 201, r.content)
        req = r.json()["data"]
        r = self.post("gm1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req))
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req))
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        self.sm.refresh_from_db(); self.gm.refresh_from_db()
        self.assertEqual(self.sm.role, "manager")
        self.assertEqual(self.gm.role, "sales_manager")

    def test_temporary_cover_blocks_holder_and_restores(self):
        self.opening_sm(6)
        r = self.post("md1", "/api/v1/roles/cover/",
                      {"role": "sales_manager",
                       "cover_staff_id": self.new.pk,
                       "reason": "SM absent"})
        self.assertEqual(r.status_code, 201, r.content)
        cover_id = r.json()["data"]["id"]
        # Holder blocked, cover acts in role under own name.
        r = self.get("sm1", "/api/v1/custody/me/")
        self.assertIn(r.status_code, (401, 403), r.content)
        self.tokens["new1"] = self.login("new1")
        r = self.get("new1", "/api/v1/auth/me/")
        self.assertEqual(r.json()["data"]["role"], "sales_manager")
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.new, material="maize").packs, 6)
        r = self.post("md1", f"/api/v1/roles/cover/{cover_id}/end/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 6)
        self.tokens["sm1"] = self.login("sm1")
        r = self.get("sm1", "/api/v1/auth/me/")
        self.assertEqual(r.json()["data"]["role"], "sales_manager")

    def test_md_never_empty_and_remove_staff_records_remain(self):
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "remove_role", "role": "md"})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["code"], "md_never_empty")
        sale = ReportedSale.objects.create(
            recorded_by=self.sm, material="wheat", packs=1, date=date.today(), pack_size_kg=10, unit_price=9000, total=9000)
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "remove_staff", "role": "sales_manager",
                       "staff_id": self.sm.pk})
        req = r.json()["data"]
        r = self.post("gm1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req))
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        self.sm.refresh_from_db()
        self.assertEqual(self.sm.status, "dismissed")
        self.assertEqual(self.sm.role, "unassigned")
        self.assertTrue(ReportedSale.objects.filter(pk=sale.pk).exists())
        r = self.get("sm1", "/api/v1/custody/me/")
        self.assertIn(r.status_code, (401, 403), r.content)


class DuplicateHolderConflictTests(RoleManagementTests):
    def test_duplicate_holders_reported_and_resolved_by_count(self):
        dup = make_user("sm_dup", "sales_manager")
        r = self.get("md1", "/api/v1/roles/")
        sm_role = [x for x in r.json()["data"]
                   if x["code"] == "sales_manager"][0]
        self.assertTrue(sm_role["conflict"])
        self.assertEqual(len(sm_role["conflict_holders"]), 2)
        r = self.post("md1", "/api/v1/role-changes/",
                      {"action": "resolve_conflict",
                       "role": "sales_manager",
                       "incoming_staff_id": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        req = r.json()["data"]
        r = self.post("gm1", f"/api/v1/role-changes/{req['id']}/count/",
                      self.count_body(req))
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("md1", f"/api/v1/role-changes/{req['id']}/approve/")
        self.assertEqual(r.status_code, 200, r.content)
        dup.refresh_from_db()
        self.assertEqual(dup.role, "unassigned")
        r = self.get("md1", "/api/v1/roles/")
        sm_role = [x for x in r.json()["data"]
                   if x["code"] == "sales_manager"][0]
        self.assertFalse(sm_role["conflict"])
        self.assertEqual(sm_role["holder"]["id"], self.sm.pk)
