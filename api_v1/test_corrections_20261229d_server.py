"""Sarah corrections 2026-12-29d (server side).

2 evidence photo permission; 4 who-holds-what pending + history;
5 MD read-only view-as scoping; 7 ETag/cache/query bounds/home;
1/6 MD dashboard cards in one response.
Contract: corrections-2026-12-29d-server-contract.md (server root).
"""
import json
from decimal import Decimal

from django.core.cache import cache as django_cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from bag_stock.models import (BagPosition, CleaningJob,
                              FinishedStoreStock, PowderHolding,
                              SalesGoodsHandover, SalesManagerStock)
from commerce.models import MoneyHandover, MoneyHandoverReceipt

from .models import Attachment, Notification
from .test_corrections_20261229 import Base, TODAY


def D(v):
    return Decimal(str(v))


class EvidencePhotoTests(Base):
    def _upload(self, who, key=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens[who]}"}
        if key:
            headers["HTTP_IDEMPOTENCY_KEY"] = key
        return self.client.post(
            "/api/v1/attachments/",
            data={"file": SimpleUploadedFile(
                "proof.jpg", b"\xff\xd8\xffproof-bytes",
                content_type="image/jpeg")},
            **headers)

    def test_party_md_gm_can_view_wrong_staff_and_unauth_cannot(self):
        r = self._upload("sm1")
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()["data"]["id"]
        # Money handover SM -> GM carrying the evidence photo.
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=5)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.post("sm1", "/api/v1/money-handovers/",
                      {"method": "cash", "amount": "8100",
                       "attachment_id": aid})
        self.assertEqual(r.status_code, 201, r.content)
        data = r.json()["data"]
        self.assertEqual(data["evidence"]["attachment_id"], aid)
        self.assertEqual(
            data["evidence"]["download_path"],
            f"/api/v1/attachments/{aid}/download/")
        # Uploader, receiving party (GM, did not upload), MD: 200.
        for who in ("sm1", "gm1", "md1"):
            for path in (f"/api/v1/attachments/{aid}/download/",
                         f"/api/v1/attachments/{aid}/evidence/",
                         f"/api/v1/evidence/{aid}/"):
                r = self.get(who, path)
                self.assertEqual(r.status_code, 200, (who, path))
                self.assertIn(b"proof-bytes", b"".join(
                    r.streaming_content) if r.streaming else r.content)
            r = self.get(who, f"/api/v1/attachments/{aid}/")
            self.assertEqual(r.status_code, 200, who)
            self.assertTrue(r.json()["data"]["url"].startswith(
                "data:image/jpeg;base64,"))
        # Wrong staff: 403 on bytes and metadata, no data URL leak.
        for who in ("fin1", "raw1", "prod1"):
            r = self.get(who, f"/api/v1/attachments/{aid}/download/")
            self.assertEqual(r.status_code, 403, who)
            r = self.get(who, f"/api/v1/attachments/{aid}/")
            self.assertEqual(r.status_code, 403, who)
            self.assertNotIn(b"proof-bytes", r.content)
        # Unauthenticated: 401.
        r = self.client.get(f"/api/v1/attachments/{aid}/download/")
        self.assertEqual(r.status_code, 401)
        # Unknown id: clean 404, never 500.
        r = self.get("md1", "/api/v1/attachments/not-a-uuid/download/")
        self.assertEqual(r.status_code, 404)

    def test_upload_duplicate_safe_with_idempotency_key(self):
        r1 = self._upload("gm1", key="evidence-dup-1")
        r2 = self._upload("gm1", key="evidence-dup-1")
        self.assertEqual(r1.status_code, 201, r1.content)
        self.assertEqual(r2.status_code, 201, r2.content)
        self.assertEqual(r1.json()["data"]["id"],
                         r2.json()["data"]["id"])
        self.assertEqual(Attachment.objects.count(), 1)


class WhoHoldsWhatTests(Base):
    def _seed(self):
        def sales(status, packs=4, received=0, shortage=0):
            return SalesGoodsHandover.objects.create(
                material="maize", packs=packs, pack_size_kg=10,
                sent_by=self.fin, recipient=self.sm, date=TODAY,
                status=status, received_packs=received,
                shortage_qty=shortage)
        self.pending = sales("pending")
        self.returned = sales("returned")
        self.shortage = sales("shortage_waiting_md", received=3,
                              shortage=1)
        self.done = sales("received", received=4)
        self.money = MoneyHandover.objects.create(
            date=TODAY, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash",
            amount=Decimal("8100"), status="pending")
        MoneyHandoverReceipt.objects.create(
            handover=self.money, amount=Decimal("3000"),
            actor=self.gm)
        self.money_done = MoneyHandover.objects.create(
            date=TODAY, sender=self.gm, recipient=self.md,
            route="gm_to_md", method="transfer",
            amount=Decimal("5000"), status="confirmed",
            decided_by=self.md, decided_at="2026-12-29T10:00:00+01:00")
        self.cleaning = CleaningJob.objects.create(
            material="wheat", cleaner="Abdullahi", issued_bags=10,
            issued_by=self.raw, date=TODAY, status="in_progress")
        self.cleaning_done = CleaningJob.objects.create(
            material="wheat", cleaner="Abdullahi", issued_bags=10,
            issued_by=self.raw, date=TODAY, status="closed")

    def test_pending_open_and_recent_history_labelled(self):
        self._seed()
        r = self.get("md1", "/api/v1/oversight/who-holds-what/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        pending = {(x["type"], x["id"]) for x in data["pending"]}
        # Open includes returned + shortage-waiting (the old
        # "Nothing open" bug), pending goods/money, bags w/ cleaners.
        self.assertIn(("sales-handovers", self.pending.pk), pending)
        self.assertIn(("sales-handovers", self.returned.pk), pending)
        self.assertIn(("sales-handovers", self.shortage.pk), pending)
        self.assertIn(("money-handovers", self.money.pk), pending)
        self.assertIn(("cleaning-jobs", self.cleaning.pk), pending)
        self.assertNotIn(("sales-handovers", self.done.pk), pending)
        self.assertEqual(data["pending_count"], len(data["pending"]))
        self.assertEqual(data["who_holds_what"], data["pending"])
        money = [x for x in data["pending"]
                 if x["type"] == "money-handovers"][0]
        self.assertEqual(D(money["amount"]), Decimal("5100"))
        self.assertEqual(money["status"], "partial")
        self.assertEqual(money["status_label"], "Partial")
        for row in data["pending"]:
            self.assertTrue(row["sender_name"], row)
            self.assertTrue(row["receiver_name"], row)
            self.assertTrue(row["receipt_number"], row)
            self.assertEqual(row["receipt_ref"], row["receipt_number"])
            self.assertTrue(row["date"] or row["created_at"], row)
            self.assertTrue(row["status_label"], row)
            self.assertTrue(row["pending"] and row["open"], row)
            self.assertFalse(row["decided"], row)
        goods = [x for x in data["pending"]
                 if x["type"] == "sales-handovers"
                 and x["id"] == self.pending.pk][0]
        self.assertEqual(goods["material"], "maize")
        self.assertEqual(goods["quantity"], 4)
        # Recent history: decided only, labelled, same shape.
        history = {(x["type"], x["id"]) for x in data["history"]}
        self.assertIn(("sales-handovers", self.done.pk), history)
        self.assertIn(("money-handovers", self.money_done.pk), history)
        self.assertIn(("cleaning-jobs", self.cleaning_done.pk), history)
        self.assertEqual(data["recent_history"], data["history"])
        for row in data["history"]:
            self.assertFalse(row["pending"], row)
            self.assertTrue(row["decided"] and row["history"], row)
            self.assertTrue(row["status_label"], row)
            self.assertTrue(row["receipt_number"], row)
        # Oversight + staff-inventories carry the same payload.
        r = self.get("md1", "/api/v1/oversight/")
        body = r.json()["data"]
        self.assertTrue(body["pending"])
        self.assertTrue(body["recent_history"])
        # MD only.
        self.assertEqual(
            self.get("gm1", "/api/v1/oversight/who-holds-what/")
            .status_code, 403)
        self.assertEqual(
            self.client.get("/api/v1/oversight/who-holds-what/")
            .status_code, 401)


class ViewAsTests(Base):
    def setUp(self):
        super().setUp()
        SalesManagerStock.objects.create(
            officer=self.sm, material="maize", pack_size_kg=10, packs=9)
        self.handover = SalesGoodsHandover.objects.create(
            material="maize", packs=3, pack_size_kg=10,
            sent_by=self.fin, recipient=self.sm, date=TODAY,
            status="pending")
        self.note = Notification.objects.create(
            user_id=self.sm.pk, title="Goods waiting", kind="handover",
            reference=f"api:sales-handovers:{self.handover.pk}",
            payload={"resource": "sales-handovers",
                     "record_id": self.handover.pk})

    def test_md_reads_scoped_to_viewed_staff(self):
        own = self.custody("sm1")
        r = self.get("md1", f"/api/v1/custody/me/?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        self.assertEqual(data["balances"], own["balances"])
        self.assertEqual(data["view_as"]["staff_id"], self.sm.pk)
        # Act-as replaces view-only (2026-12-30 item 2).
        self.assertFalse(data["read_only"])
        self.assertTrue(data["act_as"])
        # Dashboard: staff path and MD path both give SM figures.
        for path in ("/api/v1/dashboards/sales-manager/",
                     "/api/v1/dashboards/md/"):
            r = self.get("md1", f"{path}?view_as={self.sm.pk}")
            self.assertEqual(r.status_code, 200, (path, r.content))
            self.assertEqual(r.json()["data"]["role"], "sales_manager")
        # Home, needs-action, notifications, lists, detail, report.
        r = self.get("md1", f"/api/v1/home/?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["role"], "sales_manager")
        self.assertEqual(r.json()["data"]["balances"], own["balances"])
        r = self.get("md1",
                     f"/api/v1/notifications/?view_as={self.sm.pk}")
        self.assertIn(self.note.pk,
                      [n["id"] for n in r.json()["data"]])
        r = self.get("md1",
                     f"/api/v1/sales-handovers/?view_as={self.sm.pk}")
        self.assertIn(self.handover.pk,
                      [x["id"] for x in r.json()["data"]])
        r = self.get(
            "md1",
            f"/api/v1/sales-handovers/{self.handover.pk}/"
            f"?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.get("md1",
                     f"/api/v1/reports/sales-manager/"
                     f"?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        # MD-only report stays closed in SM view.
        r = self.get("md1", f"/api/v1/reports/sales/?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 403)
        # Receipt: full as the party, public-safe as a non-party.
        r = self.get("md1", f"/api/v1/receipts/SAL-{self.handover.pk}/"
                            f"?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("fields", r.json()["data"])
        r = self.get("md1", f"/api/v1/receipts/SAL-{self.handover.pk}/"
                            f"?view_as={self.raw.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("fields", r.json()["data"])

    def test_view_as_never_marks_notifications_read(self):
        r = self.get("md1", f"/api/v1/notifications/{self.note.pk}/"
                            f"?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 200, r.content)
        self.note.refresh_from_db()
        self.assertFalse(self.note.is_read)
        self.assertIsNone(self.note.read_at)

    def test_mutations_and_non_md_view_as_forbidden(self):
        # Notifications stay fenced in act-as (personal); duty
        # mutations are allowed (see test_changes_20261230).
        r = self.post("md1",
                      f"/api/v1/notifications/read-all/"
                      f"?view_as={self.sm.pk}", {})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "act_as_forbidden")
        r = self.post("md1", "/api/v1/notifications/read-all/",
                      {"view_as": self.sm.pk})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/api/v1/notifications/read-all/", data="{}",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens['md1']}",
            HTTP_X_VIEW_AS_STAFF_ID=str(self.sm.pk))
        self.assertEqual(r.status_code, 403)
        # Non-MD view-as read: 403. Unauthenticated: 401.
        for who in ("gm1", "sm1", "fin1"):
            r = self.get(who, f"/api/v1/custody/me/?view_as={self.fin.pk}")
            self.assertEqual(r.status_code, 403, who)
        r = self.client.get(f"/api/v1/custody/me/?view_as={self.sm.pk}")
        self.assertEqual(r.status_code, 401)
        # Unknown staff: 404, not 500.
        r = self.get("md1", "/api/v1/custody/me/?view_as=999999")
        self.assertEqual(r.status_code, 404)

    def test_md_own_mutations_without_view_as_unaffected(self):
        r = self.post("md1", "/api/v1/notifications/read-all/", {})
        self.assertEqual(r.status_code, 200, r.content)
        # staff_id in a BODY is a real field, not view-as context.
        r = self.post("md1", "/api/v1/opening-balances/",
                      {"staff_id": self.sm.pk, "balance_type": "packs",
                       "material": "maize", "quantity": 9})
        self.assertIn(r.status_code, (200, 201), r.content)


class MdCardsTests(Base):
    def test_all_card_figures_in_one_response(self):
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=30)
        BagPosition.objects.create(material="wheat",
                                   location="clean_store", bags=12)
        PowderHolding.objects.create(officer=self.prod,
                                     material="maize",
                                     kg=Decimal("415"))
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=14)
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=11)
        self.post("sm1", "/api/v1/reported-sales/",
                  {"material": "maize", "packs": 1,
                   "customer_name": "Adaeze"})
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()["data"]
        figures = data["figures"]
        cards = figures["cards"]
        self.assertEqual(data["cards"], cards)
        for key in ("raw", "clean", "raw_clean", "with_cleaners",
                    "production_bags", "production_flour",
                    "production_packs", "finished", "sales_managers",
                    "warehouse", "bran", "company_packs",
                    "owed_to_company", "owed_with_sales_managers",
                    "owed_with_customers", "customer_owed",
                    "sales_today", "sales_week", "sales_managers_sales",
                    "direct_sales", "sales_total"):
            self.assertIn(key, cards)
            card = cards[key]
            # Real number, or null ONLY with an explicit reason.
            if card["value"] is None:
                self.assertTrue(card.get("unknown_reason"), (key, card))
            else:
                D(card["value"])
        self.assertEqual(D(cards["raw"]["maize"]), Decimal("30"))
        self.assertEqual(D(cards["clean"]["wheat"]), Decimal("12"))
        self.assertEqual(D(cards["raw_clean"]["value"]), Decimal("42"))
        self.assertEqual(D(cards["production_flour"]["value"]),
                         Decimal("415"))
        self.assertEqual(D(cards["finished"]["value"]), Decimal("14"))
        self.assertGreater(D(cards["sales_week"]["value"]), 0)
        # Flattened top-level figures too (no nested-only fields).
        for key in ("raw_bags", "clean_bags", "raw_clean_bags",
                    "finished_packs", "sales_manager_packs",
                    "sales_week_amount", "owed_total"):
            self.assertIn(key, figures)
            self.assertIn(key, data)

    def test_unknown_flour_has_explicit_reason(self):
        PowderHolding.objects.create(officer=self.prod,
                                     material="wheat", kg=None)
        r = self.get("md1", "/api/v1/dashboards/md/")
        card = r.json()["data"]["figures"]["cards"]["production_flour"]
        self.assertTrue(card["unknown_reason"])
        self.assertEqual(card["unknown_officers"], 1)


class QueryReductionTests(Base):
    def setUp(self):
        super().setUp()
        django_cache.clear()
        FinishedStoreStock.objects.create(material="maize",
                                          pack_size_kg=10, packs=1000)
        SalesManagerStock.objects.create(officer=self.sm,
                                         material="maize",
                                         pack_size_kg=10, packs=100)
        for i in range(15):
            SalesGoodsHandover.objects.create(
                material="maize", packs=2, pack_size_kg=10,
                sent_by=self.fin, recipient=self.sm, date=TODAY,
                status="pending" if i % 3 else "received",
                received_packs=0 if i % 3 else 2)
            MoneyHandover.objects.create(
                date=TODAY, sender=self.sm, recipient=self.gm,
                route="sales_to_gm", method="cash",
                amount=Decimal("1000"), status="pending")
            Notification.objects.create(
                user_id=self.sm.pk, title=f"N{i}", kind="handover",
                reference=f"x{i}")

    def _queries(self, who, path, headers=None):
        with CaptureQueriesContext(connection) as ctx:
            r = self.client.get(
                path,
                HTTP_AUTHORIZATION=f"Bearer {self.tokens[who]}",
                **(headers or {}))
        return r, len(ctx)

    def test_query_count_bounds(self):
        # Before 2026-12-29d (same seed): MD dashboard 1442,
        # oversight 2103, custody 171, notifications 20,
        # sales-handovers list 461, staff-inventories 2325.
        bounds = [
            ("md1", "/api/v1/dashboards/md/", 320),
            ("sm1", "/api/v1/dashboards/sales-manager/", 280),
            ("md1", "/api/v1/oversight/", 850),
            ("md1", "/api/v1/oversight/who-holds-what/", 200),
            ("sm1", "/api/v1/custody/me/", 200),
            ("sm1", "/api/v1/notifications/", 60),
            ("sm1", "/api/v1/sales-handovers/?limit=5", 80),
            ("md1", "/api/v1/home/", 450),
            ("sm1", "/api/v1/home/", 450),
        ]
        for who, path, bound in bounds:
            r, n = self._queries(who, path)
            self.assertEqual(r.status_code, 200, (path, r.content[:200]))
            self.assertLessEqual(n, bound, f"{path}: {n} queries")

    def test_pagination_sane_and_page_only(self):
        r = self.get("sm1", "/api/v1/sales-handovers/?limit=5")
        body = r.json()
        self.assertEqual(len(body["data"]), 5)
        self.assertEqual(body["total"], 15)
        self.assertTrue(body["next_cursor"])
        r2 = self.get(
            "sm1",
            f"/api/v1/sales-handovers/?limit=5"
            f"&cursor={body['next_cursor']}")
        self.assertEqual(len(r2.json()["data"]), 5)
        self.assertNotEqual(body["data"][0]["id"],
                            r2.json()["data"][0]["id"])
        r = self.get("sm1", "/api/v1/sales-handovers/?limit=1000")
        self.assertEqual(r.json()["limit"], 100)

    def test_etag_304_and_change_after_write(self):
        r = self.get("md1", "/api/v1/dashboards/md/")
        etag = r.headers.get("ETag")
        self.assertTrue(etag and etag.startswith('W/"'), etag)
        self.assertIn("private", r.headers.get("Cache-Control", ""))
        r2, _ = self._queries("md1", "/api/v1/dashboards/md/",
                              {"HTTP_IF_NONE_MATCH": etag})
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.content, b"")
        r3, _ = self._queries("md1", "/api/v1/dashboards/md/",
                              {"HTTP_IF_NONE_MATCH": 'W/"stale"'})
        self.assertEqual(r3.status_code, 200)
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=7)
        r4 = self.get("md1", "/api/v1/dashboards/md/")
        self.assertNotEqual(r4.headers.get("ETag"), etag)

    @override_settings(NOOR_DASHBOARD_CACHE_TTL=15)
    def test_dashboard_cache_per_user_and_cleared_by_write(self):
        BagPosition.objects.create(material="maize",
                                   location="raw_store", bags=10)
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(
            D(r.json()["data"]["figures"]["cards"]["raw"]["maize"]),
            Decimal("10"))
        # Direct DB change ages out within TTL / write invalidation.
        BagPosition.objects.filter(material="maize",
                                   location="raw_store").update(bags=99)
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(
            D(r.json()["data"]["figures"]["cards"]["raw"]["maize"]),
            Decimal("10"))  # cached
        # Another user/role never gets the MD cached body.
        r = self.get("sm1", "/api/v1/dashboards/sales-manager/")
        self.assertEqual(r.json()["data"]["role"], "sales_manager")
        # Any successful write clears the cache: next read is fresh.
        self.post("md1", "/api/v1/notifications/read-all/", {})
        r = self.get("md1", "/api/v1/dashboards/md/")
        self.assertEqual(
            D(r.json()["data"]["figures"]["cards"]["raw"]["maize"]),
            Decimal("99"))
        django_cache.clear()

    def test_home_matches_separate_endpoints(self):
        r = self.get("sm1", "/api/v1/home/")
        self.assertEqual(r.status_code, 200, r.content)
        home = r.json()["data"]
        dash = self.get("sm1", "/api/v1/dashboards/sales-manager/") \
            .json()["data"]["figures"]
        self.assertEqual(home["figures"]["balances"],
                         dash["balances"])
        self.assertEqual(home["balances"], self.custody("sm1")["balances"])
        self.assertIn("needs_action", home)
        self.assertEqual(home["unread_count"],
                         home["quick_counts"]["unread_count"])
        self.assertEqual(home["dashboard_path"],
                         "/api/v1/dashboards/sales-manager/")
        r = self.get("md1", "/api/v1/home/")
        self.assertTrue(r.json()["data"]["cards"])
