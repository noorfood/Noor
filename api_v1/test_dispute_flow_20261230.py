"""Reject/return dispute flow (Sarah 2026-12-30).

Receiver rejects with reason -> back to sender (Pending frozen with
sender) -> Confirm return closes / Against the return alerts MD ->
MD Send to GM to reconcile -> GM Settle (outcome + note) closes.
Goods and money, both settle outcomes, wrong actors, duplicate
settle, notifications and Needs-action queues actor-only.
"""
import json
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from api_v1.models import Notification
from bag_stock.models import (FinishedHandover, FinishedProductionStock,
                              FinishedStoreStock, SalesGoodsHandover,
                              SalesManagerStock)
from commerce.models import MoneyHandover, MoneyHandoverReceipt

PW = "DemoPass123!"


def make_user(username, role):
    mapping = {"md": ("md", None), "gm": ("manager", None),
               "raw_store": ("store_officer", "raw"),
               "finished_store": ("store_officer", "finished"),
               "production": ("production_officer", None),
               "sales_manager": ("sales_manager", None)}
    r, st = mapping[role]
    u = User(username=username, full_name=username.title(), role=r,
             store_type=st, status="active")
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
    h = PBKDF2PasswordHasher(); h.iterations = 1000
    u.password_hash = make_password(PW, hasher=h); u.save()
    return u


class DisputeFlowTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md"); self.gm = make_user("gm1", "gm")
        self.prod = make_user("prod1", "production")
        self.fin = make_user("fin1", "finished_store")
        self.sm = make_user("sm1", "sales_manager")
        self.tokens = {n: self.login(n) for n in
                       ("md1", "gm1", "prod1", "fin1", "sm1")}
        FinishedProductionStock.objects.create(
            officer=self.prod, material="maize", pack_size_kg=10,
            packs=100)
        FinishedStoreStock.objects.create(
            material="maize", pack_size_kg=10, packs=100)
        from pricing.models import PriceConfig
        for channel, mat, price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"),
                ("company", "wheat", "8000")):
            PriceConfig.objects.create(
                channel=channel, material_type=mat,
                product_size="10kg", price_per_unit=Decimal(price),
                effective_from="2026-01-01", created_by=self.md)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW,
             "device_id": f"dev-{username}"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def post(self, who, path, body=None):
        return self.client.post(
            path, data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def get(self, who, path):
        return self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}")

    def sales_handover(self, packs=10):
        r = self.post("fin1", "/api/v1/sales-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": packs, "recipient": self.sm.pk})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]["id"]

    def money_handover(self, amount="5000"):
        # SM -> GM money (opening balance so the send is allowed).
        from api_v1.models import OpeningBalance
        OpeningBalance.objects.create(
            staff_id=self.sm.pk, balance_type="money", material="",
            quantity=int(amount), delta=int(amount), entered_by_id=self.md.pk)
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": amount,
                       "recipient": self.gm.pk})
        self.assertIn(r.status_code, (200, 201), r.content)
        return r.json()["data"]["id"]

    def needs_action_ids(self, who):
        r = self.get(who, "/api/v1/needs-action/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        rows = data.get("needs_action") or data.get("incoming") or []
        return {(x.get("type") or x.get("resource"), x.get("id"))
                for x in rows}

    def notif_kinds(self, user):
        return list(Notification.objects.filter(user_id=user.pk)
                    .values_list("kind", flat=True))

    # ------------------------------------------------------ goods ----
    def test_goods_reject_confirm_return(self):
        hid = self.sales_handover(10)
        # Reason required; wrong actor refused.
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/reject/", {})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("fin1", f"/api/v1/sales-handovers/{hid}/reject/",
                      {"reason": "mine"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/reject/",
                      {"reason": "Torn packs"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["dispute_stage"], "rejected_waiting_sender")
        self.assertEqual(d["status_label"],
                         "Rejected: waiting for sender")
        self.assertEqual(Decimal(d["dispute_qty"]), Decimal("10"))
        # Frozen Pending with sender: store stock untouched, receiver
        # holds nothing, sender cannot accept/edit it away.
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 100)
        self.assertFalse(SalesManagerStock.objects.filter(
            officer=self.sm, packs__gt=0).exists())
        from api_v1.balances import pending_finished_packs
        self.assertEqual(pending_finished_packs("maize", 10), 10)
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"packs": 10})
        self.assertEqual(r.status_code, 409, r.content)
        # Only sender notified; queue: sender only.
        self.assertIn("handover_returned", self.notif_kinds(self.fin))
        self.assertNotIn("handover_returned", self.notif_kinds(self.sm))
        self.assertIn(("sales-handovers", hid),
                      self.needs_action_ids("fin1"))
        self.assertNotIn(("sales-handovers", hid),
                         self.needs_action_ids("sm1"))
        # Receiver cannot confirm; sender confirms -> Available again.
        r = self.post("sm1",
                      f"/api/v1/sales-handovers/{hid}/confirm-return/", {})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("fin1",
                      f"/api/v1/sales-handovers/{hid}/confirm-return/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "returned_confirmed")
        self.assertEqual(pending_finished_packs("maize", 10), 0)
        self.assertNotIn(("sales-handovers", hid),
                         self.needs_action_ids("fin1"))

    def _goods_to_gm(self, packs=10):
        hid = self.sales_handover(packs)
        self.post("sm1", f"/api/v1/sales-handovers/{hid}/reject/",
                  {"reason": "Count short"})
        # Wrong actors at each stage.
        r = self.post("sm1",
                      f"/api/v1/sales-handovers/{hid}/against-return/",
                      {"note": "not mine"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("fin1",
                      f"/api/v1/sales-handovers/{hid}/against-return/",
                      {"note": "Count was right"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["dispute_stage"],
                         "against_waiting_md")
        # Only MD notified / queued.
        self.assertIn("return_disputed_md", self.notif_kinds(self.md))
        self.assertNotIn("return_disputed_md", self.notif_kinds(self.gm))
        self.assertIn(("sales-handovers", hid),
                      self.needs_action_ids("md1"))
        self.assertNotIn(("sales-handovers", hid),
                         self.needs_action_ids("fin1"))
        # GM cannot settle before referral; sender cannot refer.
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps", "note": "x"})
        self.assertEqual(r.status_code, 409, r.content)
        r = self.post("fin1", f"/api/v1/sales-handovers/{hid}/send-to-gm/",
                      {})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("md1", f"/api/v1/sales-handovers/{hid}/send-to-gm/",
                      {"note": "Reconcile please"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["dispute_stage"],
                         "with_gm_reconcile")
        self.assertIn("return_dispute_referred_gm",
                      self.notif_kinds(self.gm))
        self.assertIn(("sales-handovers", hid),
                      self.needs_action_ids("gm1"))
        self.assertNotIn(("sales-handovers", hid),
                         self.needs_action_ids("md1"))
        return hid

    def test_goods_against_settle_receiver_keeps(self):
        hid = self._goods_to_gm(10)
        # Outcome + note both required; MD cannot settle.
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"note": "agreed"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps"})
        self.assertEqual(r.status_code, 422, r.content)
        r = self.post("md1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps", "note": "agreed"})
        self.assertEqual(r.status_code, 403, r.content)
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps",
                       "note": "Counted together: 10 packs with SM"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["status"], "received")
        self.assertEqual(d["dispute_stage"], "settled")
        self.assertEqual(d["dispute_settle_outcome"], "receiver_keeps")
        # Custody moved exactly once.
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 90)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 10)
        # Duplicate settle: same outcome idempotent, other refused,
        # no double move either way.
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps", "note": "again"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["data"].get("idempotent"))
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "return_to_sender", "note": "flip"})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 10)
        # Parties notified; receipt lines carry the whole story.
        self.assertIn("return_dispute_settled", self.notif_kinds(self.fin))
        self.assertIn("return_dispute_settled", self.notif_kinds(self.sm))
        labels = [x["label"] for x in d["dispute_receipt_lines"]]
        self.assertEqual(labels, ["Rejection reason",
                                  "Against the return",
                                  "Sent to GM to reconcile",
                                  "GM settle outcome", "GM settle note",
                                  "Settled by"])
        self.assertNotIn(("sales-handovers", hid),
                         self.needs_action_ids("gm1"))

    def test_goods_against_settle_return_to_sender(self):
        hid = self._goods_to_gm(6)
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "return_to_sender",
                       "note": "Packs back in store, counted"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "returned_confirmed")
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 100)
        self.assertFalse(SalesManagerStock.objects.filter(
            officer=self.sm, packs__gt=0).exists())
        from api_v1.balances import pending_finished_packs
        self.assertEqual(pending_finished_packs("maize", 10), 0)

    def test_goods_part_accept_then_reject_remainder(self):
        hid = self.sales_handover(10)
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/accept/",
                      {"packs": 4, "entry_type": "partial"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.post("sm1", f"/api/v1/sales-handovers/{hid}/reject/",
                      {"reason": "Rest torn"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Decimal(r.json()["data"]["dispute_qty"]),
                         Decimal("6"))
        self.post("fin1", f"/api/v1/sales-handovers/{hid}/against-return/",
                  {})
        self.post("md1", f"/api/v1/sales-handovers/{hid}/send-to-gm/", {})
        r = self.post("gm1", f"/api/v1/sales-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps", "note": "SM keeps 6"})
        self.assertEqual(r.status_code, 200, r.content)
        obj = SalesGoodsHandover.objects.get(pk=hid)
        self.assertEqual(obj.received_packs, 10)
        self.assertEqual(SalesManagerStock.objects.get(
            officer=self.sm, material="maize").packs, 10)
        self.assertEqual(FinishedStoreStock.objects.get(
            material="maize").packs, 90)

    # ------------------------------------------------------ money ----
    def test_money_reject_confirm_return(self):
        hid = self.money_handover("5000")
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/reject/",
                      {"reason": "Cash short"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["status"], "review")
        self.assertEqual(d["dispute_stage"], "rejected_waiting_sender")
        from api_v1.balances import money_pending
        self.assertEqual(money_pending(self.sm.pk), Decimal("5000"))
        # Receiver cannot confirm while frozen.
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/confirm/", {})
        self.assertEqual(r.status_code, 409, r.content)
        self.assertIn("money_returned", self.notif_kinds(self.sm))
        self.assertIn(("money-handovers", hid),
                      self.needs_action_ids("sm1"))
        r = self.post("sm1",
                      f"/api/v1/money-handovers/{hid}/confirm-return/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "returned_confirmed")
        self.assertEqual(money_pending(self.sm.pk), Decimal("0"))
        self.assertFalse(MoneyHandoverReceipt.objects.filter(
            handover_id=hid).exists())

    def _money_to_gm(self, amount="5000"):
        hid = self.money_handover(amount)
        self.post("gm1", f"/api/v1/money-handovers/{hid}/reject/",
                  {"reason": "Cash short"})
        r = self.post("sm1",
                      f"/api/v1/money-handovers/{hid}/against-return/",
                      {"note": "Full cash was sent"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(("money-handovers", hid),
                      self.needs_action_ids("md1"))
        r = self.post("md1", f"/api/v1/money-handovers/{hid}/send-to-gm/",
                      {})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(("money-handovers", hid),
                      self.needs_action_ids("gm1"))
        return hid

    def test_money_against_settle_receiver_keeps(self):
        hid = self._money_to_gm("5000")
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps",
                       "note": "Counted: full cash with GM"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "confirmed")
        receipts = MoneyHandoverReceipt.objects.filter(handover_id=hid)
        self.assertEqual(receipts.count(), 1)
        self.assertEqual(receipts.first().amount, Decimal("5000"))
        # Duplicate settle moves nothing twice.
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/settle/",
                      {"outcome": "receiver_keeps", "note": "again"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(MoneyHandoverReceipt.objects.filter(
            handover_id=hid).count(), 1)
        self.assertIn("return_dispute_settled", self.notif_kinds(self.sm))

    def test_money_against_settle_return_to_sender(self):
        hid = self._money_to_gm("3000")
        r = self.post("gm1", f"/api/v1/money-handovers/{hid}/settle/",
                      {"outcome": "return_to_sender",
                       "note": "Cash handed back to SM"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["status"], "returned_confirmed")
        self.assertFalse(MoneyHandoverReceipt.objects.filter(
            handover_id=hid).exists())
        from api_v1.balances import money_pending
        self.assertEqual(money_pending(self.sm.pk), Decimal("0"))

    def test_finished_handover_dispute_labels(self):
        r = self.post("prod1", "/api/v1/finished-handovers/",
                      {"material": "maize", "pack_size_kg": "10",
                       "packs": 5})
        hid = r.json()["data"]["id"]
        r = self.post("fin1", f"/api/v1/finished-handovers/{hid}/reject/",
                      {"reason": "Wrong size"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["viewer_status"], "pending")
        det = self.get("prod1", f"/api/v1/finished-handovers/{hid}/")
        dd = det.json()["data"]
        self.assertEqual(dd["viewer_status"], "waiting")
        self.assertEqual([a["label"] for a in dd["dispute_actions"]],
                         ["Confirm return", "Against the return"])
        obj = FinishedHandover.objects.get(pk=hid)
        self.assertEqual(obj.returned_packs, 0)  # still frozen Pending


class WebsiteDisputeFlowTests(TestCase):
    login = DisputeFlowTests.login
    post = DisputeFlowTests.post
    get = DisputeFlowTests.get

    def setUp(self):
        DisputeFlowTests.setUp(self)
    """Website detail pages drive the same state machine."""

    def web(self, user):
        from django.test import Client
        from django.urls import reverse
        user.set_password('fictional-test-only-983!')
        user.save()
        c = Client()
        r = c.post(reverse('login'), {'username': user.username,
                   'password': 'fictional-test-only-983!'})
        self.assertEqual(r.status_code, 302)
        return c

    def test_website_finished_reject_against_refer_settle(self):
        from django.urls import reverse
        from bag_stock.models import FinishedHandover
        h = FinishedHandover.objects.create(
            sent_by=self.prod, recipient=self.fin, material='maize',
            pack_size_kg=10, packs=6, date='2026-12-30', status='pending')
        url = reverse('operations:finished_detail', args=[h.pk])
        store = self.web(self.fin)
        r = store.get(url)
        self.assertContains(r, 'Reject handover')
        r = store.post(url, {'action': 'flag', 'review-reason': 'Bags torn'})
        self.assertEqual(r.status_code, 302)
        h.refresh_from_db()
        self.assertEqual(h.dispute_stage, 'rejected_waiting_sender')
        prod = self.web(self.prod)
        r = prod.get(url)
        self.assertContains(r, 'Confirm return')
        self.assertContains(r, 'Against the return')
        self.assertContains(r, 'Bags torn')
        prod.post(url, {'action': 'dispute_against', 'note': 'Counted'})
        h.refresh_from_db()
        self.assertEqual(h.dispute_stage, 'against_waiting_md')
        md = self.web(self.md)
        r = md.get(url)
        self.assertContains(r, 'Send to GM to reconcile')
        md.post(url, {'action': 'dispute_refer', 'note': 'Please check'})
        h.refresh_from_db()
        self.assertEqual(h.dispute_stage, 'with_gm_reconcile')
        gm = self.web(self.gm)
        r = gm.get(url)
        self.assertContains(r, 'Settle')
        self.assertContains(r, 'Returned to sender')
        self.assertContains(r, 'Receiver keeps')
        gm.post(url, {'action': 'dispute_settle',
                      'outcome': 'return_to_sender',
                      'note': 'Goods back with production'})
        h.refresh_from_db()
        self.assertEqual(h.dispute_stage, 'settled')
        self.assertEqual(h.status, 'returned_confirmed')
        r = prod.get(url)
        self.assertContains(r, 'GM settle note')
