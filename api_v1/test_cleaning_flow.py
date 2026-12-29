"""Owner 2026-12-27: Send to Clean / Receive Clean Bags server flow."""
import json
from datetime import date

from django.test import TestCase

from bag_stock.models import BagPosition, CleaningJob

from .models import Notification
from .test_handover_workflow import PW, make_user


class CleaningFlowTests(TestCase):
    def setUp(self):
        self.md = make_user("md1", "md")
        self.gm = make_user("gm1", "gm")
        self.raw = make_user("raw1", "raw_store")
        self.tokens = {n: self.login(n) for n in ("md1", "gm1", "raw1")}
        for loc in ("raw_store", "cleaning", "clean_store"):
            BagPosition.objects.update_or_create(
                material="maize", location=loc, defaults={"bags": 100})

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/",
                             data=json.dumps({"username": username,
                                              "password": PW}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        return data.get("access_token") or data.get("token") or data["access"]

    def call(self, user, method, path, body=None):
        fn = getattr(self.client, method.lower())
        if method == "GET":
            return fn(path, HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")
        return fn(path, data=json.dumps(body or {}),
                  content_type="application/json",
                  HTTP_AUTHORIZATION=f"Bearer {self.tokens[user]}")

    def send(self, bags=20, cleaner="Abdullahi"):
        r = self.call("raw1", "POST", "/api/v1/cleaning-jobs/",
                      {"material": "maize", "cleaner": cleaner,
                       "issued_bags": bags, "date": "2026-12-20"})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["data"]

    def test_send_in_progress_partial_stays_final_short_alerts_md(self):
        data = self.send()
        self.assertEqual(data["status"], "in_progress")
        self.assertEqual(data["status_label"], "In Progress")
        self.assertEqual(data["reference"], f"CLN-{data['id']}")
        jid = data["id"]

        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 8, "return_type": "partial",
                       "date": "2026-12-21"})
        self.assertEqual(r.status_code, 201, r.content)
        job = CleaningJob.objects.get(pk=jid)
        self.assertEqual(job.status, "in_progress")

        # Sarah 2026-12-29: final short without shortage
        # confirmation is refused and stays open.
        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 9, "return_type": "final",
                       "reason": "Two bags torn", "date": "2026-12-22"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is partial, not full.", r.json()["message"])
        # With shortage confirmed: Closed with shortage + MD alerted.
        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 9, "return_type": "final",
                       "shortage_confirmed": True,
                       "reason": "Two bags torn", "date": "2026-12-22"})
        self.assertEqual(r.status_code, 201, r.content)
        job.refresh_from_db()
        self.assertEqual(job.status, "shortage_waiting_md")
        self.assertEqual(job.shortage_qty, 3)
        self.assertTrue(job.counts_differ)
        rows = Notification.objects.filter(
            kind="cleaning_count_difference", user_id=self.md.pk)
        self.assertEqual(rows.count(), 1)
        payload = rows.get().payload
        self.assertEqual(payload["cleaner"], "Abdullahi")
        self.assertEqual(payload["material"], "maize")
        self.assertEqual(payload["quantity_sent"], 20)
        self.assertEqual(payload["total_received"], 17)
        self.assertEqual(payload["shortfall"], 3)
        self.assertEqual(payload["reason"], "Two bags torn")

        # Receipt: sent, each return qty/date, status.
        r = self.call("raw1", "GET", f"/api/v1/cleaning-jobs/{jid}/")
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()["data"]
        self.assertEqual(out["status"], "shortage_waiting_md")
        self.assertEqual(out["status_label"], "Shortage: waiting for MD")
        self.assertEqual(out["quantity_sent"], 20)
        self.assertEqual(out["total_received"], 17)
        self.assertEqual(out["shortfall_bags"], 3)
        self.assertEqual(
            [(x["quantity_received"], x["date"], x["return_type"])
             for x in out["returns"]],
            [(8, "2026-12-21", "partial"), (9, "2026-12-22", "final")])
        self.assertEqual(out["returns"][1]["reason"], "Two bags torn")

    def test_final_short_without_reason_still_alerts_md(self):
        jid = self.send(bags=10, cleaner="Bello")["id"]
        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 7, "is_final": True,
                       "shortage_confirmed": True,
                       "date": "2026-12-21"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(CleaningJob.objects.get(pk=jid).status,
                         "shortage_waiting_md")
        row = Notification.objects.get(
            kind="cleaning_count_difference", user_id=self.md.pk)
        self.assertEqual(row.payload["cleaner"], "Bello")
        self.assertEqual(row.payload["shortfall"], 3)
        self.assertEqual(row.payload["reason"], "")

    def test_partial_full_amount_stays_in_progress_over_flagged(self):
        # Sarah 2026-12-29: partial == expected and over-return are
        # refused with exact messages; nothing phantom is recorded.
        jid = self.send(bags=10)["id"]
        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 10, "return_type": "partial",
                       "date": "2026-12-21"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertIn("This is full, not partial.", r.json()["message"])
        r = self.call("raw1", "POST", f"/api/v1/cleaning-jobs/{jid}/returns/",
                      {"clean_bags": 12, "return_type": "final",
                       "date": "2026-12-22"})
        self.assertEqual(r.status_code, 422, r.content)
        job = CleaningJob.objects.get(pk=jid)
        self.assertEqual(job.status, "in_progress")
