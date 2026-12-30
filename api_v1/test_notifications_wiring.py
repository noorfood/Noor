"""Notification wiring tests: real services + API actions must create the
right in-app rows for the right people, and nobody unrelated.

Fictional users only. Push transport is faked via
settings.NOOR_PUSH_TRANSPORT; no network, no live data.
"""
import json
import uuid
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from api_v1 import notifications as core
from api_v1.models import ApiRecord, Device, Notification

PW = "FictionalPass123!"


def make_user(username, role, store_type=None):
    u = User(username=username, full_name="Test " + username, role=role,
             store_type=store_type, status="active")
    u.set_password(PW)
    u.save()
    return u


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, token, title, body, data):
        self.sent.append((token, title, body, dict(data)))


def kinds_for(user):
    return set(Notification.objects.filter(user_id=user.pk)
               .values_list("kind", flat=True))


class WiringBase(TestCase):
    def setUp(self):
        self.md = make_user("wire_md", "md")
        self.gm = make_user("wire_gm", "manager")
        self.sm = make_user("wire_sm", "sales_manager")
        self.raw = make_user("wire_raw", "store_officer", "raw")
        self.finished = make_user("wire_fin", "store_officer", "finished")
        self.prod = make_user("wire_prod", "production_officer")
        self.today = timezone.localdate()
        # Stage 2 opening stock fixture.
        from bag_stock.models import FinishedStoreStock as _FSS
        for _m in ("maize", "wheat"):
            _FSS.objects.update_or_create(material=_m, pack_size_kg=10,
                                          defaults={"packs": 10000})
        from api_v1.models import OpeningBalance as _OB
        for _u in (self.sm, self.gm):
            _OB.objects.create(staff_id=_u.pk, balance_type="money",
                               material="", quantity=100000,
                               delta=100000, entered_by_id=self.md.pk)

    def login(self, username):
        r = self.client.post("/api/v1/auth/login/", data=json.dumps(
            {"username": username, "password": PW, "device_id": "wire-dev"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["data"]["access"]

    def hdr(self, token, **extra):
        h = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        h.update(extra)
        return h

    def post(self, path, token, body):
        return self.client.post(path, data=json.dumps(body),
                                content_type="application/json",
                                **self.hdr(token))


class ServiceWiringTests(WiringBase):
    def test_handover_waiting_then_outcome_and_no_unrelated(self):
        from bag_stock.models import BagPosition
        from bag_stock import services
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=10)
        transfer = services.send_to_production(
            key=str(uuid.uuid4()), date=self.today, material="maize", bags=5,
            weight_kg=None, sender=self.raw, recipient=self.prod)
        self.assertIn("handover_waiting", kinds_for(self.prod))
        self.assertNotIn("handover_waiting", kinds_for(self.md))
        self.assertNotIn("handover_waiting", kinds_for(self.gm))
        self.assertNotIn("handover_waiting", kinds_for(self.sm))

        services.decide_transfer(transfer_id=transfer.pk, actor=self.prod,
                                 accept=True)
        self.assertIn("handover_accepted", kinds_for(self.raw))
        # No money/config/staff noise from a plain handover.
        all_kinds = set(Notification.objects.values_list("kind", flat=True))
        self.assertEqual(all_kinds, {"handover_waiting", "handover_accepted"})

    def test_handover_reject_tells_sender_only(self):
        # Sarah 2026-12-30: reject alerts only the sender (Confirm
        # return / Against the return); MD is alerted only if the
        # sender goes against the return.
        from bag_stock.models import BagPosition
        from bag_stock import services
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=10)
        transfer = services.send_to_production(
            key=str(uuid.uuid4()), date=self.today, material="maize", bags=5,
            weight_kg=None, sender=self.raw, recipient=self.prod)
        services.decide_transfer(transfer_id=transfer.pk, actor=self.prod,
                                 accept=False, reason="Count differs")
        self.assertIn("handover_returned", kinds_for(self.raw))
        self.assertNotIn("handover_returned", kinds_for(self.gm))
        self.assertNotIn("handover_returned", kinds_for(self.md))
        self.assertNotIn("handover_disputed", kinds_for(self.raw))

    def test_cleaning_count_difference_needs_review(self):
        from bag_stock.models import BagPosition
        from bag_stock import services
        BagPosition.objects.create(material="maize", location="raw_store",
                                   bags=10)
        job = services.send_to_cleaner(
            key=str(uuid.uuid4()), date=self.today, material="maize",
            cleaner="Fictional Cleaner", bags=10, weight_kg=None,
            actor=self.raw)
        self.assertNotIn("cleaning_return_waiting", kinds_for(self.raw))  # no self-FYI
        services.receive_from_cleaner(
            key=str(uuid.uuid4()), job_id=job.pk, date=self.today,
            clean_bags=8, clean_weight_kg=None, loss_weight_kg=None,
            is_final=True, actor=self.raw)
        # Final shortfall: MD only.
        self.assertIn("cleaning_count_difference", kinds_for(self.md))
        self.assertNotIn("cleaning_count_difference", kinds_for(self.gm))
        self.assertNotIn("needs_review", kinds_for(self.md))  # no duplicate generic
        self.assertNotIn("needs_review", kinds_for(self.gm))

    def test_money_waiting_confirmed_md_and_correction(self):
        from commerce import services
        handover = services.report_money_handover(
            actor=self.sm, recipient_id=self.gm.pk, key=str(uuid.uuid4()),
            date=self.today, method="transfer", amount="5000")
        self.assertIn("money_waiting", kinds_for(self.gm))
        services.decide_money_handover(handover_id=handover.pk, actor=self.gm,
                                       decision="confirmed")
        self.assertIn("money_confirmed", kinds_for(self.sm))
        self.assertNotIn("money_confirmed", kinds_for(self.md))

        # GM -> MD: MD is the receiver who confirms.
        handover2 = services.report_money_handover(
            actor=self.gm, recipient_id=self.md.pk, key=str(uuid.uuid4()),
            date=self.today, method="transfer", amount="4000")
        self.assertIn("money_waiting", kinds_for(self.md))
        services.decide_money_handover(handover_id=handover2.pk,
                                       actor=self.md, decision="confirmed")
        self.assertIn("money_confirmed", kinds_for(self.gm))

        # Correction on the first handover's receipt.
        receipt = handover.receipts.first()
        correction = services.request_money_correction(
            actor=self.gm, handover_id=handover.pk, kind="receipt",
            target_id=receipt.pk, key=str(uuid.uuid4()),
            reason="Wrong amount recorded")
        self.assertIn("correction_requested", kinds_for(self.md))
        services.decide_money_correction(
            actor=self.md, correction_id=correction.pk,
            decision="approved", note="Checked")
        self.assertIn("correction_decided", kinds_for(self.gm))

    def test_push_uses_fake_transport_and_generic_text(self):
        from bag_stock.models import BagPosition
        from bag_stock import services
        core.register_device(self.prod, "wire-dev",
                             push_token="fictional-token", platform="android")
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=10)
        transport = FakeTransport()
        with override_settings(NOOR_PUSH_TRANSPORT=transport):
            services.send_to_production(
                key=str(uuid.uuid4()), date=self.today, material="maize",
                bags=5, weight_kg=None, sender=self.raw, recipient=self.prod)
        self.assertEqual(len(transport.sent), 1)
        token, title, body, data = transport.sent[0]
        self.assertEqual(token, "fictional-token")
        self.assertEqual(data["event"], "handover_waiting")
        row = Notification.objects.get(user_id=self.prod.pk,
                                       kind="handover_waiting")
        self.assertEqual(row.push_status, "sent")


class ApiWiringTests(WiringBase):
    def test_set_cost_via_api_config_changed_md_receipt(self):
        from procurement.models import RawMaterialReceipt
        receipt = RawMaterialReceipt.objects.create(
            date=self.today, material_type="maize", supplier="Fictional",
            num_bags=10, received_by=self.raw)
        md = self.login("wire_md")
        r = self.post(f"/api/v1/raw-receipts/{receipt.pk}/cost/", md,
                      {"cost_per_bag": "1000", "cost_status": "approved"})
        self.assertIn(r.status_code, (200, 201), r.content)
        receipt.refresh_from_db()
        self.assertEqual(str(receipt.cost_per_bag), "1000.00")
        # Owner rule: MD setting cost is FYI, no notification at all.
        self.assertNotIn("config_changed", kinds_for(self.md))

    def test_warehouse_verify_via_api(self):
        from finished_store.models import Warehouse, WarehouseDelivery
        warehouse = Warehouse.objects.create(name="Fictional Warehouse")
        delivery = WarehouseDelivery.objects.create(
            warehouse=warehouse, warehouse_name="Fictional Depot",
            state="Kano", delivery_name="Fictional run",
            supply_to="Fictional Receiver", supply_to_phone="0800",
            driver_name="Driver", driver_phone="0801",
            material_type="maize",
            quantity=10, date=self.today, recorded_by=self.finished)
        gm = self.login("wire_gm")
        r = self.post(f"/api/v1/warehouse-deliveries/{delivery.pk}/verify/",
                      gm, {"password": PW, "decision": "verified"})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertIn("warehouse_verified", kinds_for(self.finished))

    def test_warehouse_create_waiting_verification_gm(self):
        from finished_store.models import Warehouse
        warehouse = Warehouse.objects.create(name="Fictional Warehouse 2",
                                             state="Kano")
        from bag_stock.models import FinishedStoreStock
        FinishedStoreStock.objects.update_or_create(
            material="maize", pack_size_kg=10, defaults={"packs": 100})
        md = self.login("wire_md")
        r0 = self.client.put(
            "/api/v1/warehouse-prices/",
            data='{"maize_price": "8000", "wheat_price": "8500"}',
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {md}")
        self.assertEqual(r0.status_code, 200, r0.content)
        fin = self.login("wire_fin")
        r = self.post("/api/v1/warehouse-deliveries/", fin, {
            "warehouse_id": warehouse.pk,
            "warehouse_name": "Fictional Warehouse 2", "state": "Kano",
            "driver_name": "Driver", "driver_phone": "0801",
            "delivery_name": "Fictional run",
            "supply_to": "Fictional Receiver", "supply_to_phone": "0800",
            "quantity": 10, "material_type": "maize",
            "product_size": "10kg", "date": self.today.isoformat()})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertIn("warehouse_waiting_verification", kinds_for(self.gm))

    def test_credit_blocked_notifies_and_dedupes(self):
        ApiRecord.objects.create(kind="credit-limits",
                                 payload={"default_limit": "500000"})
        sm = self.login("wire_sm")
        body = {"customer": "Fictional", "credit_amount": "600000",
                "outstanding_balance": "0"}
        r = self.post("/api/v1/reported-sales/", sm, body)
        self.assertEqual(r.status_code, 422, r.content)
        self.assertNotIn("credit_blocked", kinds_for(self.sm))
        self.assertIn("credit_blocked", kinds_for(self.md))
        self.assertIn("credit_override_requested", kinds_for(self.md))
        before = Notification.objects.filter(kind="credit_blocked").count()
        r = self.post("/api/v1/reported-sales/", sm, body)
        self.assertEqual(r.status_code, 422, r.content)
        after = Notification.objects.filter(kind="credit_blocked").count()
        self.assertEqual(before, after)  # same reference: deduped

    def test_devices_register_unregister_and_logout_deactivates(self):
        sm = self.login("wire_sm")
        r = self.client.patch("/api/v1/devices/me/", data=json.dumps(
            {"device_id": "wire-dev", "push_token": "fictional-token",
             "platform": "android"}), content_type="application/json",
            **self.hdr(sm))
        self.assertEqual(r.status_code, 200, r.content)
        dev = Device.objects.get(user_id=self.sm.pk, device_id="wire-dev")
        self.assertEqual(dev.push_token, "fictional-token")
        self.assertTrue(dev.is_active)

        r = self.client.patch("/api/v1/devices/me/", data=json.dumps(
            {"device_id": "wire-dev", "push_token": ""}),
            content_type="application/json", **self.hdr(sm))
        self.assertEqual(r.status_code, 200, r.content)
        dev.refresh_from_db()
        self.assertEqual(dev.push_token, "")
        self.assertFalse(dev.is_active)

        # Re-register, then logout deactivates.
        self.client.patch("/api/v1/devices/me/", data=json.dumps(
            {"device_id": "wire-dev", "push_token": "fictional-token-2",
             "platform": "android"}), content_type="application/json",
            **self.hdr(sm))
        dev.refresh_from_db()
        self.assertTrue(dev.is_active)
        r = self.post("/api/v1/auth/logout/", sm, {})
        self.assertEqual(r.status_code, 200, r.content)
        dev.refresh_from_db()
        self.assertFalse(dev.is_active)

    def test_notifications_list_unread_count_and_preferences(self):
        # Attention kinds only: suppressed FYI kinds (team_event etc.)
        # are never shown or counted as unread (no phantom badge).
        Notification.objects.create(user_id=self.sm.pk, title="One",
                                    kind="handover_waiting")
        Notification.objects.create(user_id=self.sm.pk, title="Two",
                                    kind="handover_waiting")
        sm = self.login("wire_sm")
        r = self.client.get("/api/v1/notifications/", **self.hdr(sm))
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["unread_count"], 2)
        self.assertIn("preferences", body)
        nid = body["data"][0]["id"]
        r = self.post(f"/api/v1/notifications/{nid}/read/", sm,
                      {"preferences": {"team": False}})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["data"]["unread_count"], 1)
        self.assertFalse(r.json()["data"]["preferences"]["team"])
        r = self.client.get("/api/v1/notifications/", **self.hdr(sm))
        self.assertFalse(r.json()["preferences"]["team"])

    def test_staff_create_and_suspend_via_api(self):
        md = self.login("wire_md")
        r = self.post("/api/v1/staff/", md, {
            "username": "wire_new",
            "full_name": "Fictional New", "password": "wire-temp-pass-1!"})
        self.assertEqual(r.status_code, 201, r.content)
        new_id = r.json()["data"]["id"]
        self.assertNotIn("staff_changed", kinds_for(self.md))  # person only
        self.assertTrue(Notification.objects.filter(
            user_id=new_id, kind="staff_changed").exists())
        r = self.post(f"/api/v1/staff/{new_id}/suspend/", md, {})
        self.assertEqual(r.status_code, 200, r.content)
        # MD suspended them himself: no self-notification.
        self.assertNotIn("security_alert", kinds_for(self.md))

    def test_reset_request_security_alert_md(self):
        sm = self.login("wire_sm")
        r = self.post("/api/v1/auth/reset-requests/", sm,
                      {"username": "wire_sm"})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertIn("security_alert", kinds_for(self.md))

    def test_expense_threshold_via_api(self):
        # Sarah 2026-12-30: MD records; GM history is notified, no
        # approval-needed notification for the MD's own expense.
        gm = self.login("wire_gm")
        r = self.post("/api/v1/expenses/", gm, {
            "amount": "60000", "description": "Fictional big expense",
            "date": self.today.isoformat(),
            "receipt_attachment_id": "att-1"})
        self.assertEqual(r.status_code, 403, r.content)
        md = self.login("wire_md")
        r = self.post("/api/v1/expenses/", md, {
            "amount": "60000", "description": "Fictional big expense",
            "date": self.today.isoformat(),
            "receipt_attachment_id": "att-1"})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertNotIn("expense_recorded", kinds_for(self.gm))  # 2026-12-30d
        self.assertNotIn("expense_approval_needed", kinds_for(self.md))

    def test_target_via_api_config_and_sm_progress(self):
        md = self.login("wire_md")
        r = self.post("/api/v1/targets/", md, {
            "sales_manager": self.sm.pk, "material_type": "maize",
            "product_size": "10kg", "month": self.today.month,
            "year": self.today.year, "target_qty": 100})
        self.assertIn(r.status_code, (200, 201), r.content)
        self.assertNotIn("config_changed", kinds_for(self.md))
        self.assertNotIn("target_progress", kinds_for(self.sm))

    def test_notify_failure_never_fails_business_action(self):
        from bag_stock.models import BagPosition
        from bag_stock import services
        BagPosition.objects.create(material="maize", location="clean_store",
                                   bags=10)
        with mock.patch.object(core, "notify_event",
                               side_effect=RuntimeError("boom")):
            transfer = services.send_to_production(
                key=str(uuid.uuid4()), date=self.today, material="maize",
                bags=5, weight_kg=None, sender=self.raw,
                recipient=self.prod)
        self.assertIsNotNone(transfer.pk)
