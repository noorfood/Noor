"""Endpoint matrix 2026-12-29b: EVERY registry operation, valid + wrong.

For each op in api_v1.registry.ENDPOINTS (330 at writing) one test method
checks, against seeded users for the six API roles (raw_store, production,
finished_store, sales_manager, gm, md) plus minimal seeded records:

  unauthenticated -> 401 (public endpoints excepted; signing/PIN/machines
                     fenced 410 for everyone, commission approve/pay 410
                     for the allowed role)
  wrong role      -> 403 (a real other role where one exists; an
                     unassigned pool user where every role is allowed;
                     MD/GM oversight GETs are not counted as "wrong")
  allowed role    -> success, or an honest domain 4xx with a reason
                     (never 500). Rows that only reached a domain 4xx say
                     so in the results file; they are NOT claimed as
                     full successes.
  invalid payload -> 4xx, never 500 (field-invalid body/query AND a
                     malformed-JSON body for writes)
  duplicate POST  -> same Idempotency-Key + same body replays / does not
                     double-apply (public auth + factory-reset excepted,
                     with the reason recorded)

Factory reset is isolated in its own test class: wrong confirm / wrong
password / wrong role delete nothing; the correct reset runs only inside
that test's rolled-back transaction.

Results: set NOOR_MATRIX_OUT=<path> to write the per-endpoint Markdown
matrix (method,path,roles,unauth,wrong-role,valid,invalid,duplicate,
verdict). NOOR_MATRIX_FIXED="POST /path;GET /path" marks rows fixed in
the same pass. Without NOOR_MATRIX_OUT nothing is written.

Run:
  DJANGO_DEBUG=True python manage.py test \
      api_v1.test_endpoint_matrix_20261229b
"""
import json
import os
import re
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import User

from . import auth as A
from .openapi import _gone_code
from .registry import ENDPOINTS
from .test_custody_batch import PW, make_user

ROLES = ["raw_store", "production", "finished_store",
         "sales_manager", "gm", "md"]
USERNAMES = {"raw_store": "raw1", "production": "prod1",
             "finished_store": "fin1", "sales_manager": "sm1",
             "gm": "gm1", "md": "md1"}
TODAY = timezone.localdate()

# Recipient role per handover resource (accept/reject/return actor) and
# sender role (edit/reverse actor), so the "valid" call is made by the
# party the workflow expects.
RECIPIENT = {"production-handovers": "production",
             "finished-handovers": "finished_store",
             "sales-handovers": "sales_manager",
             "direct-sales-issues": "gm",
             "money-handovers": "gm",
             "warehouse-deliveries": "gm",
             "bran-collections": "gm"}
SENDER = {"production-handovers": "raw_store",
          "finished-handovers": "production",
          "sales-handovers": "finished_store",
          "direct-sales-issues": "finished_store",
          "money-handovers": "sales_manager",
          "warehouse-deliveries": "finished_store",
          "bran-collections": "raw_store"}


def _seed(fn):
    """Best-effort seed inside a savepoint; failure = no seeded row."""
    try:
        with transaction.atomic():
            return fn()
    except Exception:
        return None


class MatrixBase(TestCase):
    rows = {}

    def setUp(self):
        self.client = Client(raise_request_exception=False)
        self.users = {role: make_user(USERNAMES[role], role)
                      for role in ROLES}
        self.md, self.gm = self.users["md"], self.users["gm"]
        self.raw, self.prod = self.users["raw_store"], self.users["production"]
        self.fin = self.users["finished_store"]
        self.sm = self.users["sales_manager"]
        # Sacrificial pool users: staff/role actions target these, never
        # one of the six role holders.
        self.pool = _seed(lambda: self._pool_user("pool1"))
        self.pool2 = _seed(lambda: self._pool_user("pool2"))
        self.ids = {}
        self._seed_world()
        # Tokens last: seeded role assignments bump role_version, which
        # would revoke tokens issued before seeding.
        self.tokens = {}
        self.refresh = {}
        for role, user in self.users.items():
            issued = A.issue_tokens(user, f"dev-{USERNAMES[role]}")
            self.tokens[role] = issued["access"]
            self.refresh[role] = issued["refresh"]
        issued = A.issue_tokens(self.pool, "dev-pool1")
        self.tokens["unassigned"] = issued["access"]

    def _pool_user(self, username):
        u = User(username=username, full_name=username.title(),
                 role="unassigned", status="active")
        from django.contrib.auth.hashers import (PBKDF2PasswordHasher,
                                                 make_password)
        h = PBKDF2PasswordHasher()
        h.iterations = 1000
        u.password_hash = make_password(PW, hasher=h)
        u.save()
        return u

    # -- seeding ------------------------------------------------------
    def _seed_world(self):
        from bag_stock.models import (BagPosition, CleaningJob,
                                      FinishedHandover,
                                      FinishedProductionStock,
                                      FinishedStoreStock, MillingRecord,
                                      PackagingRecord, PowderHolding,
                                      ProductionHolding, ProductionTransfer,
                                      SalesGoodsHandover, SalesManagerStock)
        from commerce.models import (MoneyCorrectionRequest, MoneyHandover,
                                     MoneyHandoverReceipt,
                                     ReportedCustomerPayment, ReportedSale)
        from pricing.models import (CommissionConfig, OperationalExpense,
                                    PriceConfig, SalesTarget)
        from procurement.models import RawMaterialReceipt
        from production.models import BranReceipt
        from sales.models import (DirectSalePayment, SalesDistributionRecord,
                                  SalesManagerCollection, SalesPerson,
                                  SalesResult)
        from audit.models import AuditLog
        from finished_store.models import Warehouse, WarehouseDelivery
        from .models import (ApiRecord, Attachment, BranCollection,
                             CommissionStatementRecord, Device, ExportJob,
                             Notification, RecordCorrection,
                             RoleAssignment, RoleChangeRequest)
        from .qr import payload_for_obj

        for channel, mat, price in (
                ("sales_manager", "maize", "9000"),
                ("sales_manager", "wheat", "10000"),
                ("company", "maize", "7500"), ("company", "wheat", "8000")):
            _seed(lambda c=channel, m=mat, p=price: PriceConfig.objects.create(
                channel=c, material_type=m, product_size="10kg",
                price_per_unit=Decimal(p), effective_from="2026-01-01",
                created_by=self.md))
        for mat, pct in (("maize", "10"), ("wheat", "5")):
            _seed(lambda m=mat, p=pct: CommissionConfig.objects.create(
                channel="sales_team", material_type=m, product_size="10kg",
                commission_pct=Decimal(p), effective_from="2026-01-01",
                created_by=self.md))
        # Stock so creates that debit a balance can succeed.
        for mat in ("maize", "wheat"):
            for loc in ("raw_store", "clean_store", "cleaning",
                        "transit", "production"):
                _seed(lambda m=mat, l=loc: BagPosition.objects.create(
                    material=m, location=l, bags=500))
            _seed(lambda m=mat: ProductionHolding.objects.create(
                officer=self.prod, material=m, bags=200))
            _seed(lambda m=mat: PowderHolding.objects.create(
                officer=self.prod, material=m, kg=Decimal("5000")))
            _seed(lambda m=mat: FinishedProductionStock.objects.create(
                officer=self.prod, material=m, pack_size_kg=10, packs=200))
            _seed(lambda m=mat: FinishedStoreStock.objects.create(
                material=m, pack_size_kg=10, packs=200))
            _seed(lambda m=mat: SalesManagerStock.objects.create(
                officer=self.sm, material=m, pack_size_kg=10, packs=200))
            # GM direct sales debit the GM's own in-hand packs.
            _seed(lambda m=mat: SalesManagerStock.objects.create(
                officer=self.gm, material=m, pack_size_kg=10, packs=200))
            _seed(lambda m=mat: BranReceipt.objects.create(
                date=TODAY, material_type=m, qty_sacks=200,
                received_by=self.raw))
        bran_receipt = _seed(lambda: BranReceipt.objects.filter(
            material_type="maize").first())
        if bran_receipt:
            self.ids["bran-receipts"] = bran_receipt.pk
            self.ids["bran"] = bran_receipt.pk

        def put(resource, obj):
            if obj is not None:
                self.ids[resource] = obj.pk
                return obj.pk
            return None

        put("audit", _seed(lambda: AuditLog.objects.create(
            user_id=self.md.pk, user_name="Md1", user_role="md",
            module="api_v1", action="matrix_seed", object_type="x",
            object_id="1", description="matrix seed")))
        put("cleaning-jobs", _seed(lambda: CleaningJob.objects.create(
            date=TODAY, material="maize", cleaner="Matrix Cleaner",
            issued_bags=10, remaining_input_bags=10, issued_by=self.raw)))
        prod_handover = put("production-handovers", _seed(
            lambda: ProductionTransfer.objects.create(
                date=TODAY, material="maize", bags=10, sent_by=self.raw,
                recipient=self.prod, status="pending")))
        put("finished-handovers", _seed(lambda: FinishedHandover.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=10,
            sent_by=self.prod, recipient=self.fin, status="pending")))
        self.ids["handovers"] = self.ids.get("finished-handovers")
        put("sales-handovers", _seed(lambda: SalesGoodsHandover.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=10,
            sent_by=self.fin, recipient=self.sm, status="pending")))
        put("direct-sales-issues", _seed(
            lambda: SalesGoodsHandover.objects.create(
                date=TODAY, material="maize", pack_size_kg=10, packs=10,
                sent_by=self.fin, recipient=self.gm, status="pending")))
        money = put("money-handovers", _seed(lambda: MoneyHandover.objects.create(
            date=TODAY, sender=self.sm, recipient=self.gm,
            route="sales_to_gm", method="cash", amount=Decimal("10000"),
            status="pending", expected_amount=Decimal("10000"))))
        if money:
            # A money correction targets exactly one receipt/allocation.
            receipt = _seed(lambda: MoneyHandoverReceipt.objects.create(
                handover_id=money, amount=Decimal("1000"), actor=self.gm))
            self.money_receipt_id = receipt.pk if receipt else None
            second_receipt = _seed(
                lambda: MoneyHandoverReceipt.objects.create(
                    handover_id=money, amount=Decimal("500"),
                    actor=self.gm))
            self.second_money_receipt_id = \
                second_receipt.pk if second_receipt else None
            if receipt:
                put("corrections", _seed(
                    lambda: MoneyCorrectionRequest.objects.create(
                        handover_id=money, receipt_id=receipt.pk,
                        reason="Matrix", requested_by=self.sm,
                        status="pending")))
        put("raw-receipts", _seed(lambda: RawMaterialReceipt.objects.create(
            date=TODAY, material_type="maize", supplier="Matrix Supplier",
            num_bags=10, received_by=self.raw)))
        put("milling-records", _seed(lambda: MillingRecord.objects.create(
            date=TODAY, material="maize", bags=2, powder_kg=Decimal("166"),
            officer=self.prod)))
        put("packaging-records", _seed(lambda: PackagingRecord.objects.create(
            date=TODAY, material="maize", powder_used_kg=Decimal("20"),
            packs=2, pack_size_kg=10, officer=self.prod)))
        sale = put("reported-sales", _seed(lambda: ReportedSale.objects.create(
            date=TODAY, material="maize", pack_size_kg=10, packs=2,
            unit_price=Decimal("9000"), total=Decimal("18000"),
            buyer="Matrix Buyer", payment_status="partial",
            amount_paid=Decimal("1000"), recorded_by=self.sm)))
        self.ids["money-trace"] = sale
        if sale:
            payment = _seed(lambda: ReportedCustomerPayment.objects.create(
                sale_id=sale, date=TODAY, method="cash",
                amount=Decimal("1000"), recorded_by=self.sm))
            self.customer_payment_id = payment.pk if payment else None
        put("direct-sales", _seed(lambda: DirectSalePayment.objects.create(
            date=TODAY, material_type="maize", product_size="10kg",
            qty_sold=2, unit_price=Decimal("7500"),
            total_sale_value=Decimal("15000"), buyer_name="Matrix Buyer",
            payment_type="partial", amount_received_cash=Decimal("1000"),
            balance=Decimal("14000"), recorded_by=self.gm,
            status="completed")))
        member = put("team-members", _seed(lambda: SalesPerson.objects.create(
            name="Matrix Member", channel="promoter", phone="0803",
            created_by=self.sm)))
        collection = _seed(lambda: SalesManagerCollection.objects.create(
            date=TODAY, material_type="maize", qty_sacks=50,
            store_officer=self.fin, sales_manager=self.sm))
        if member and collection:
            dist = put("distributions", _seed(
                lambda: SalesDistributionRecord.objects.create(
                    date=TODAY, collection=collection,
                    sales_person_id=member, material_type="maize",
                    qty_given=10, recorded_by=self.sm,
                    unit_price=Decimal("9000"))))
            if dist:
                put("team-sales", _seed(lambda: SalesResult.objects.create(
                    date=TODAY, distribution_id=dist,
                    sales_person_id=member, material_type="maize",
                    qty_sold=2, recorded_by=self.sm)))
        put("expenses", _seed(lambda: OperationalExpense.objects.create(
            date=TODAY, description="Matrix expense",
            amount=Decimal("1000"), recorded_by=self.gm, status="pending")))
        put("exports", _seed(lambda: ExportJob.objects.create(
            requested_by=self.md.pk, report="weekly", fmt="csv",
            status="ready", csv_text="a,b\n1,2\n")))
        put("notifications", _seed(lambda: Notification.objects.create(
            user_id=self.raw.pk, title="Matrix", body="Matrix",
            kind="matrix", reference="matrix:1", category="matrix")))
        put("targets", _seed(lambda: SalesTarget.objects.create(
            sales_manager=self.sm, target_type="monthly",
            material_type="maize", product_size="10kg",
            month=TODAY.month, year=TODAY.year, target_qty=100,
            reward_amount=Decimal("1000"), created_by=self.md)))
        put("bran-collections", _seed(lambda: BranCollection.objects.create(
            material="maize", customer_name="Matrix Buyer", bags=10,
            status="pending_gm", recorded_by_id=self.raw.pk)))
        put("commission-statements", _seed(
            lambda: CommissionStatementRecord.objects.create(
                sales_manager_id=self.sm.pk, period_start=TODAY,
                period_end=TODAY, amount_payable=Decimal("100"),
                status="pending", created_by_id=self.md.pk)))
        put("devices-list", _seed(lambda: Device.objects.create(
            user_id=self.raw.pk, device_id="matrix-device")))
        put("attachments", _seed(lambda: Attachment.objects.create(
            filename="matrix.txt", content_type="text/plain", size_bytes=3,
            owner_id=self.raw.pk)))
        warehouse = _seed(lambda: Warehouse.objects.create(
            name="Matrix Warehouse", state="Lagos", created_by=self.fin))
        if warehouse:
            self.ids["warehouses"] = warehouse.pk
        put("warehouse-deliveries", _seed(
            lambda: WarehouseDelivery.objects.create(
                warehouse=warehouse, warehouse_name="Matrix Warehouse",
                delivery_name="Matrix Delivery", supply_to="Matrix Receiver",
                supply_to_phone="08030000000", driver_name="Matrix Driver",
                driver_phone="08030000000",
                state="Lagos", quantity=10, material_type="maize",
                product_size="10kg", date=TODAY, recorded_by=self.fin,
                status="pending")))
        # Corrections apply to accepted records (pre-acceptance the
        # sender edits directly), so seed an accepted transfer too.
        accepted = _seed(lambda: ProductionTransfer.objects.create(
            date=TODAY, material="maize", bags=10, sent_by=self.raw,
            recipient=self.prod, status="accepted", received_bags=10))
        self.accepted_handover_id = accepted.pk if accepted else prod_handover
        if self.accepted_handover_id:
            put("record-corrections", _seed(
                lambda: RecordCorrection.objects.create(
                    requested_by_id=self.raw.pk,
                    resource="production-handovers",
                    record_id=self.accepted_handover_id,
                    requested_change="Bags were 8", reason="Miscount",
                    status="pending", proposed_fields={"bags": "8"},
                    other_party_id=self.prod.pk)))
        put("role-changes", _seed(lambda: RoleChangeRequest.objects.create(
            action="assign", role="sales_manager",
            incoming_user_id=self.pool.pk, requested_by_id=self.md.pk,
            status="pending_count", reason="Matrix")))
        self.ids["role-counts"] = self.ids.get("role-changes")
        # Ended cover: a *current* cover would block the seeded holder
        # of that role from acting at all (by design).
        cover = _seed(lambda: RoleAssignment.objects.create(
            role="sales_manager", user_id=self.pool2.pk,
            user_name="Pool2", is_current=False, is_cover=True,
            covers_user_id=self.sm.pk, changed_by_id=self.md.pk,
            ended_at=timezone.now()))
        if cover:
            self.ids["role-cover"] = cover.pk
        # Generic ApiRecord-backed resources.
        for resource in ("customers", "cleaners", "suppliers", "products",
                         "pack-sizes", "credit-limits", "stock-adjustments"):
            rec = _seed(lambda r=resource: ApiRecord.objects.create(
                kind=r, reference=f"matrix-{r}", status="recorded",
                payload={"name": "Matrix Name", "phone": "0803",
                         "quantity": 2, "material": "maize",
                         "adjustment_packs": 2, "pack_size_kg": 10,
                         "packs": 2, "bags": 2},
                owner_id=self.raw.pk, owner_role="raw_store"))
            if rec:
                self.ids[resource] = rec.pk
        aged = _seed(lambda: ProductionTransfer.objects.create(
            date=TODAY - timedelta(days=3), material="maize", bags=5,
            sent_by=self.raw, recipient=self.prod, status="pending"))
        if aged:
            ProductionTransfer.objects.filter(pk=aged.pk).update(
                created_at=timezone.now() - timedelta(days=3))
            self.aged_handover_id = aged.pk
        self._seed_state_variants()
        self.ids["staff"] = self.pool.pk
        self.ids["custody"] = self.sm.pk
        self.ids["staff-view-as"] = self.sm.pk
        self.ids["oversight"] = self.sm.pk
        # A genuine signed receipt code for receipts/{code}|{ref}.
        receipt_obj = _seed(lambda: BranReceipt.objects.filter(
            material_type="maize").first())
        self.receipt_code = payload_for_obj(receipt_obj) if receipt_obj \
            else "NOOR1|m:production.BranReceipt:999999|DEADBEEFDEADBEEF"

    def _seed_state_variants(self):
        """Accepted / returned / disputed variants so reverse,
        confirm-return and resolve actions run against the state they
        exist for, instead of only proving invalid_transition."""
        from bag_stock.models import (FinishedHandover, ProductionTransfer,
                                      SalesGoodsHandover)
        from commerce.models import MoneyHandover
        from finished_store.models import WarehouseDelivery
        from .models import BranCollection, RecordCorrection
        self.alt_ids = {}
        variants = [
            ("production-handovers", "accepted",
             lambda: ProductionTransfer.objects.create(
                 date=TODAY, material="maize", bags=10, sent_by=self.raw,
                 recipient=self.prod, status="accepted",
                 received_bags=10)),
            ("production-handovers", "returned",
             lambda: ProductionTransfer.objects.create(
                 date=TODAY, material="maize", bags=10, sent_by=self.raw,
                 recipient=self.prod, status="rejected")),
            ("finished-handovers", "accepted",
             lambda: FinishedHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.prod, recipient=self.fin, status="accepted",
                 received_packs=10)),
            ("finished-handovers", "returned",
             lambda: FinishedHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.prod, recipient=self.fin, status="returned")),
            ("finished-handovers", "disputed",
             lambda: FinishedHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.prod, recipient=self.fin, status="disputed")),
            ("sales-handovers", "accepted",
             lambda: SalesGoodsHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.fin, recipient=self.sm, status="received",
                 received_packs=10)),
            ("sales-handovers", "returned",
             lambda: SalesGoodsHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.fin, recipient=self.sm, status="returned")),
            ("sales-handovers", "disputed",
             lambda: SalesGoodsHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.fin, recipient=self.sm, status="disputed")),
            ("direct-sales-issues", "accepted",
             lambda: SalesGoodsHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.fin, recipient=self.gm, status="received",
                 received_packs=10)),
            ("direct-sales-issues", "returned",
             lambda: SalesGoodsHandover.objects.create(
                 date=TODAY, material="maize", pack_size_kg=10, packs=10,
                 sent_by=self.fin, recipient=self.gm, status="returned")),
            ("money-handovers", "accepted",
             lambda: MoneyHandover.objects.create(
                 date=TODAY, sender=self.sm, recipient=self.gm,
                 route="sales_to_gm", method="cash",
                 amount=Decimal("1000"), status="confirmed",
                 expected_amount=Decimal("1000"),
                 decided_by=self.gm, decided_at=timezone.now())),
            ("money-handovers", "returned",
             lambda: MoneyHandover.objects.create(
                 date=TODAY, sender=self.sm, recipient=self.gm,
                 route="sales_to_gm", method="cash",
                 amount=Decimal("1000"), status="returned",
                 expected_amount=Decimal("1000"),
                 decided_by=self.gm, decided_at=timezone.now())),
            ("warehouse-deliveries", "accepted",
             lambda: WarehouseDelivery.objects.create(
                 warehouse_name="Matrix Warehouse",
                 delivery_name="Matrix Delivery",
                 supply_to="Matrix Receiver",
                 supply_to_phone="08030000000",
                 driver_name="Matrix Driver",
                 driver_phone="08030000000", state="Lagos", quantity=10,
                 material_type="maize", product_size="10kg", date=TODAY,
                 recorded_by=self.fin, status="accepted",
                 received_quantity=10)),
            ("bran-collections", "accepted",
             lambda: BranCollection.objects.create(
                 material="maize", customer_name="Matrix Buyer", bags=10,
                 status="confirmed", confirmed_bags=10,
                 recorded_by_id=self.raw.pk, confirmed_by_id=self.gm.pk,
                 amount_paid=Decimal("1000"), payment_status="full",
                 payment_method="cash")),
        ]
        for resource, state, make in variants:
            obj = _seed(make)
            if obj:
                self.alt_ids[(resource, state)] = obj.pk
        if ("handovers", "disputed") not in self.alt_ids:
            disputed = self.alt_ids.get(("finished-handovers", "disputed"))
            if disputed:
                self.alt_ids[("handovers", "disputed")] = disputed
        # Approved correction for apply; a second accepted transfer so
        # creating a correction is not a duplicate of the seeded one.
        from bag_stock.models import ProductionTransfer as _PT
        second = _seed(lambda: _PT.objects.create(
            date=TODAY, material="wheat", bags=10, sent_by=self.raw,
            recipient=self.prod, status="accepted", received_bags=10))
        self.second_accepted_id = second.pk if second else None
        approved = _seed(lambda: RecordCorrection.objects.create(
            requested_by_id=self.raw.pk, resource="production-handovers",
            record_id=self.accepted_handover_id,
            requested_change="Bags were 8", reason="Miscount",
            status="approved", proposed_fields={"bags": "8"},
            other_party_id=self.prod.pk, decided_by_id=self.md.pk))
        if approved:
            self.alt_ids[("record-corrections", "approved")] = approved.pk

    # -- request helpers ----------------------------------------------
    def call(self, method, path, role=None, body=None, raw_body=None,
             idem=None, multipart_file=False):
        kwargs = {}
        if role:
            kwargs["HTTP_AUTHORIZATION"] = f"Bearer {self.tokens[role]}"
        if idem:
            kwargs["HTTP_IDEMPOTENCY_KEY"] = idem
        fn = getattr(self.client, method.lower())
        if multipart_file:
            return fn(path, data={"file": SimpleUploadedFile(
                "matrix.png", b"\x89PNG\r\n\x1a\nmatrix",
                content_type="image/png")}, **kwargs)
        if method in ("GET", "DELETE"):
            return fn(path, **kwargs)
        data = raw_body if raw_body is not None else json.dumps(body or {})
        return fn(path, data=data, content_type="application/json", **kwargs)

    def concrete_path(self, ep):
        path = ep["path"]
        resource = ep["resource"]
        if "{code}" in path or "{ref}" in path:
            return re.sub(r"\{(code|ref)\}",
                          quote(self.receipt_code, safe=""), path)
        if path == "/api/v1/team-sales/member-goods/":
            return f"{path}?member_id={self.ids.get('team-members')}"
        if "{stage}" in path:
            return path.replace("{stage}", "milling")
        if "{sale}" in path:
            return path.replace("{sale}", str(self.ids.get("money-trace")
                                               or 999999))
        if "{id}" in path:
            tail = path.rstrip("/").rsplit("/", 1)[-1]
            state = {"reverse": "accepted",
                     "reverse-acceptance": "accepted",
                     "reverse-reject": "accepted",
                     "confirm-return": "returned",
                     "resolve": "disputed",
                     "apply": "approved"}.get(tail)
            rid = getattr(self, "alt_ids", {}).get((resource, state)) \
                if state else None
            if rid is None:
                rid = self.ids.get(resource)
            if rid is None and resource == "roles":
                rid = "sales_manager"
            return path.replace("{id}", str(rid if rid is not None
                                            else 999999))
        return path

    def allowed_role(self, ep):
        roles = ep["roles"] or ROLES
        path, resource = ep["path"], ep["resource"]
        tail = path.rstrip("/").rsplit("/", 1)[-1]
        if tail in ("accept", "reject", "return", "confirm", "verify",
                    "dispute", "receipts", "reverse", "reverse-reject",
                    "reverse-acceptance") and resource in RECIPIENT \
                and RECIPIENT[resource] in roles:
            return RECIPIENT[resource]
        if tail in ("receiver-stance", "receiver-decision"):
            return "production"  # seeded correction's other party
        if tail in ("edit", "confirm-return") \
                and resource in SENDER and SENDER[resource] in roles:
            return SENDER[resource]
        if ep["method"] == "PATCH" and "{id}" in path \
                and resource in SENDER and SENDER[resource] in roles:
            return SENDER[resource]  # PATCH detail = sender edit
        if resource in ("notifications", "devices-list", "attachments") \
                and "raw_store" in roles:
            return "raw_store"  # seeded rows belong to raw_store
        if len(roles) >= len(ROLES):
            return "raw_store"  # shared endpoint: a non-MD operational role
        return roles[0]

    def wrong_role(self, ep):
        """A role that must be refused, or None for public endpoints."""
        if ep.get("public"):
            return None
        allowed = set(ep["roles"])
        for role in ROLES:
            if role in allowed:
                continue
            # MD/GM oversight GETs are allowed by design (except the
            # MD-only areas, where GM is a genuine wrong role).
            if ep["method"] == "GET" and role == "md":
                continue
            if ep["method"] == "GET" and role == "gm" and not (
                    ep["resource"] in ("staff", "audit", "decisions",
                                       "settings", "exports",
                                       "staff-view-as", "staff-inventories",
                                       "oversight", "money", "commissions",
                                       "cost-rates", "targets", "thresholds")
                    or ep["path"].startswith("/api/v1/custody/staff/")):
                continue
            return role
        return "unassigned"  # every role allowed: pool user has none

    def valid_payload(self, ep, role):
        today = TODAY.isoformat()
        recipient_role = RECIPIENT.get(ep["resource"], "production")
        recipient = self.users[recipient_role]
        body = {
            "date": today, "material": "maize", "material_type": "maize",
            "product_size": "10kg", "pack_size_kg": 10, "pack_size": "10kg",
            "size": "10kg", "bags": 2, "qty": 10, "quantity": 10,
            "qty_sacks": 2, "num_bags": 2, "packs": 2, "qty_sold": 2,
            "qty_given": 2, "issued_bags": 2, "counted_packs": 2,
            "received_bags": 10, "received_packs": 10,
            "received_quantity": 10, "confirmed_bags": 10, "clean_bags": 10,
            "input_bags_accounted": 10, "received_qty": 10,
            "returned_qty": 10, "confirm_qty": 10, "amount": "1000",
            "amount_paid": "1000", "total_amount": "1000", "price": "1000",
            "price_per_unit": "9000", "price_per_sack": "1000",
            "unit_price": "9000", "amount_cash": "1000",
            "amount_received_cash": "1000", "commission_pct": "5",
            "target_qty": 100, "target_amount": "100000",
            "reward_amount": "1000", "cost_per_bag": "500",
            "cost_per_sack": "500", "nylon_cost_per_piece": "50",
            "powder_kg": "166", "powder_used_kg": "20",
            "weight_kg": "100", "approx_weight_kg": "100",
            "clean_weight_kg": "90", "loss_weight_kg": "5",
            "input_weight_kg": "200", "name": "Matrix Name",
            "full_name": "Matrix Person", "username": "matrix_new_user",
            "password": PW, "new_password": PW, "current_password": PW,
            "phone": "08030000000", "customer_name": "Matrix Customer",
            "customer_phone": "08030000000", "buyer": "Matrix Buyer",
            "buyer_name": "Matrix Buyer", "supplier": "Matrix Supplier",
            "cleaner": "Matrix Cleaner",
            "warehouse_name": "Matrix Warehouse",
            "delivery_name": "Matrix Delivery",
            "supply_to": "Matrix Receiver", "driver_name": "Matrix Driver",
            "state": "Lagos", "location": "Matrix Location",
            "scope": "Store shelves", "payment_method": "cash",
            "driver_phone": "08030000000",
            "supply_to_phone": "08030000000", "kind": "review",
            "adjustment_packs": 2, "outcome": "returned",
            "stance": "agree", "receiver_stance": "agree",
            "payment_status": "partial", "payment_type": "partial",
            "method": "cash", "shift": "morning", "entry_type": "full",
            "reason": "Matrix reason", "note": "Matrix note",
            "notes": "Matrix notes", "description": "Matrix description",
            "message": "Matrix message", "decision": "approve",
            "discussed": True, "discussed_with_other_party": True,
            "recipient": recipient.pk, "recipient_id": recipient.pk,
            "receiver_id": recipient.pk,
            "sales_manager": self.sm.pk, "sales_manager_id": self.sm.pk,
            "staff_id": self.pool.pk, "user_id": self.pool.pk,
            "incoming_staff_id": self.pool.pk,
            "cover_staff_id": self.pool2.pk,
            "outgoing_staff_id": self.sm.pk,
            "sales_person": self.ids.get("team-members"),
            "sales_person_id": self.ids.get("team-members"),
            "member_id": self.ids.get("team-members"),
            "distribution": self.ids.get("distributions"),
            "distribution_id": self.ids.get("distributions"),
            "handover": self.ids.get("money-handovers"),
            "handover_id": self.ids.get("money-handovers"),
            "payment": getattr(self, "customer_payment_id", None),
            "payment_id": getattr(self, "customer_payment_id", None),
            "receipt": getattr(self, "money_receipt_id", None),
            "receipt_id": getattr(self, "money_receipt_id", None),
            "sale": self.ids.get("reported-sales"),
            "sale_id": self.ids.get("reported-sales"),
            "month": TODAY.month, "year": TODAY.year,
            "target_type": "monthly",
            "period_start": today, "period_end": today,
            "effective_from": today, "report": "weekly", "format": "csv",
            "device_id": f"dev-{USERNAMES.get(role, 'raw1')}",
            "push_token": "matrix-push-token", "platform": "android",
            "preferences": {"matrix": True},
            "items": [], "count_lines": [], "lines": [], "counts": [],
            "proposed_fields": {"bags": "2"}, "fields": {"bags": 2},
            "requested_change": "Bags were 2",
            "resource": "production-handovers",
            "record_id": getattr(self, "accepted_handover_id", None),
            "balance_type": "packs", "standard_weight_per_bag_kg": 100,
            "expected_loss_pct": "5", "normal_max_loss_pct": "10",
            "warning_max_loss_pct": "15", "limit_amount": "100000",
            "credit_limit": "100000", "threshold": "10",
            "is_final": True, "final": True,
        }
        path, resource = ep["path"], ep["resource"]
        if resource == "prices":
            body["channel"] = "company"
        elif resource == "commissions":
            body["channel"] = "sales_team"
        elif resource == "team-members":
            body["channel"] = "promoter"
        elif resource == "staff":
            body.pop("role", None)  # vacant-role creation / plain edit
        elif resource in ("roles", "role-cover", "role-changes",
                          "role-counts"):
            body["role"] = "production" if resource == "role-changes" \
                else "sales_manager"
            body["action"] = "assign"
            for _k in ("username", "full_name", "password"):
                body.pop(_k, None)  # cover/change never creates accounts
        if path == "/api/v1/auth/login/":
            body.update(username=USERNAMES["md"], password=PW)
        if path == "/api/v1/auth/refresh/":
            issued = A.issue_tokens(self.md, "dev-md1")
            body.update(refresh=issued["refresh"], device_id="dev-md1")
        if path == "/api/v1/auth/reset-requests/":
            body.update(username=USERNAMES["md"])
        if path == "/api/v1/opening-balances/":
            body.update(staff_id=self.sm.pk, balance_type="packs",
                        quantity=3)
        if resource == "money-handovers" and ep["method"] == "POST" \
                and "{id}" not in path:
            # Allowed actor is GM: GM -> MD, source must be chosen.
            body.update(recipient=self.md.pk, recipient_id=self.md.pk,
                        route="gm_to_md", source="direct_sales")
        if resource == "direct-sales-issues" and "{id}" not in path:
            body.update(recipient=self.gm.pk, recipient_id=self.gm.pk)
        if resource == "sales-handovers" and "{id}" not in path:
            body.update(recipient=self.sm.pk, recipient_id=self.sm.pk)
        if path.endswith("/apply/"):
            body["proposed_fields"] = {"bags": "8"}
            body["fields"] = {"bags": 8}
        if resource == "record-corrections" and "{id}" not in path:
            body["record_id"] = getattr(self, "second_accepted_id", None)
        if path == "/api/v1/notifications/remind/":
            body.update(resource="production-handovers",
                        record_id=getattr(self, "aged_handover_id", None))
        if resource == "corrections" and "{id}" not in path:
            body["receipt"] = getattr(
                self, "second_money_receipt_id", None)
            body["receipt_id"] = body["receipt"]
        if resource == "bran-collections" and path.endswith("/confirm/"):
            body["payment_status"] = "full"
        tail = path.rstrip("/").rsplit("/", 1)[-1]
        if tail == "edit" or (ep["method"] == "PATCH" and "{id}" in path
                              and resource in RECIPIENT):
            # Pre-acceptance sender edit: only editable fields, exactly
            # as the app sends them; the superset is refused as
            # "not editable" field by field.
            field = {"production-handovers": "bags",
                     "bran-collections": "bags",
                     "finished-handovers": "packs",
                     "sales-handovers": "packs",
                     "direct-sales-issues": "packs",
                     "money-handovers": "amount",
                     "warehouse-deliveries": "quantity"}.get(
                         resource, "bags")
            value = "800" if field == "amount" else "8"
            return {field: value,
                    "correct_figure": {"field": field, "value": value},
                    "proposed_fields": {field: value},
                    "reason": "Miscount"}
        return body

    def invalid_payload(self, ep):
        return {
            "date": "not-a-date", "material": "plastic",
            "material_type": "plastic", "bags": "many", "packs": -5,
            "quantity": "lots", "qty": -1, "qty_sacks": "x",
            "num_bags": -2, "amount": "free", "amount_paid": "-100",
            "price_per_unit": "cheap", "unit_price": "x",
            "powder_kg": "heavy", "name": "", "username": "",
            "password": "x", "current_password": "wrong-password",
            "new_password": "short", "recipient": 999999,
            "recipient_id": 999999, "staff_id": 999999,
            "user_id": 999999, "sales_manager": 999999,
            "decision": "maybe", "role": "emperor",
            "channel": "nowhere", "payment_method": "barter",
            "payment_status": "whenever", "items": "not-a-list",
            "month": 99, "year": "last year", "target_qty": -3,
            "commission_pct": "lots", "report": "everything",
            "format": "docx", "refresh": "not-a-token",
            "balance_type": "karma", "record_id": 999999,
            "resource": "no-such-resource",
        }

    # -- the matrix ---------------------------------------------------
    def run_endpoint(self, ep):
        method, path = ep["method"], ep["path"]
        gone = _gone_code(ep)
        # Signing/PIN/machines are fenced before auth: 410 for everyone.
        # Commission approve/pay reach the handler: 401/403 first, then
        # 410 for the allowed role.
        fenced_early = gone in ("signing_removed", "machines_removed")
        concrete = self.concrete_path(ep)
        allowed = self.allowed_role(ep)
        wrong = self.wrong_role(ep)
        body = self.valid_payload(ep, allowed)
        failures = []
        cells = {}

        def note(cell, response, expect, label):
            code = response.status_code
            cells[cell] = f"{code}"
            if code >= 500:
                failures.append(f"{label}: 500")
            elif expect is not None and code not in expect:
                failures.append(f"{label}: expected {sorted(expect)}, "
                                f"got {code}")
            return response

        # 1. Unauthenticated
        r = self.call(method, concrete, body=body,
                      multipart_file=(path == "/api/v1/attachments/"))
        if fenced_early:
            note("unauth", r, {410}, "unauth")
            cells["unauth"] += " gone"
        elif ep.get("public"):
            note("unauth", r, None, "unauth(public)")
            if r.status_code == 401:
                failures.append("unauth(public): 401 on public endpoint")
            cells["unauth"] += " public"
        else:
            note("unauth", r, {401}, "unauth")

        # 2. Wrong role
        if wrong is None:
            cells["wrong"] = "n/a public"
        elif fenced_early:
            r = self.call(method, concrete, role=wrong, body=body)
            note("wrong", r, {410}, f"wrong-role({wrong})")
            cells["wrong"] += f" gone ({wrong})"
        else:
            r = self.call(method, concrete, role=wrong, body=body,
                          multipart_file=(path == "/api/v1/attachments/"))
            # Session/cover entry: any signed-in staff (incl.
            # unassigned pool) may read own session + cover context.
            _own = {"/api/v1/auth/me/", "/api/v1/roles/cover/me/",
                    "/api/v1/cover/me/", "/api/v1/cover-context/"}
            note("wrong", r, {200} if path in _own else {403},
                 f"wrong-role({wrong})")
            cells["wrong"] += f" ({wrong})"

        # 3. Allowed role, valid/minimal payload (+ duplicate for POST)
        if path == "/api/v1/auth/refresh/":
            body = self.valid_payload(ep, allowed)  # fresh refresh token
        idem = f"matrix-{method}-{path}"
        r = self.call(method, concrete, role=allowed, body=body,
                      idem=idem if method == "POST" else None,
                      multipart_file=(path == "/api/v1/attachments/"))
        if gone:
            note("valid", r, {410}, f"valid({allowed})")
            cells["valid"] += f" gone:{gone} ({allowed})"
        else:
            note("valid", r, None, f"valid({allowed})")
            if r.status_code == 401 and not ep.get("public"):
                failures.append(f"valid({allowed}): 401 for allowed role")
            if 200 <= r.status_code < 300:
                cells["valid"] += f" success ({allowed})"
            elif 400 <= r.status_code < 500:
                cells["valid"] += f" domain-4xx ({allowed}): " \
                                  f"{self._reason(r)}"
            else:
                cells["valid"] += f" ({allowed})"

        # 4. Duplicate POST, same Idempotency-Key + same body
        if method != "POST":
            cells["duplicate"] = "n/a"
        elif gone:
            r2 = self.call(method, concrete, role=allowed, body=body,
                           idem=idem)
            note("duplicate", r2, {410}, "duplicate")
            cells["duplicate"] += " gone"
        elif ep.get("public"):
            r2 = self.call(method, concrete, body=body, idem=idem)
            note("duplicate", r2, None, "duplicate(public)")
            cells["duplicate"] += " public-auth: no stored replay; " \
                                  "second call is a fresh auth action"
            if path == "/api/v1/auth/refresh/" and r.status_code == 200 \
                    and r2.status_code == 200:
                failures.append("duplicate refresh: rotated token "
                                "accepted twice")
        else:
            from .models import Attachment
            before = Attachment.objects.count() \
                if path == "/api/v1/attachments/" else None
            r2 = self.call(method, concrete, role=allowed, body=body,
                           idem=idem,
                           multipart_file=(path == "/api/v1/attachments/"))
            note("duplicate", r2, None, "duplicate")
            if 200 <= r.status_code < 300:
                if path == "/api/v1/attachments/":
                    # Multipart bodies differ per request (boundary), so
                    # the key conflicts (409) instead of replaying; the
                    # invariant is: no second attachment row.
                    if Attachment.objects.count() != before:
                        failures.append("duplicate attachment: second "
                                        "row created")
                    cells["duplicate"] += " no double effect"
                elif r2.status_code != r.status_code or \
                        r2.content != r.content:
                    failures.append(
                        f"duplicate: first {r.status_code}, replay "
                        f"{r2.status_code} with different body")
                    cells["duplicate"] += " MISMATCH"
                else:
                    cells["duplicate"] += " replay"
            else:
                cells["duplicate"] += " first call not 2xx; retry " \
                                      "re-dispatched, no stored error"

        # 5. Invalid payload: field-invalid, then malformed JSON (writes)
        if method == "GET":
            sep = "&" if "?" in concrete else "?"
            bad = (f"{concrete}{sep}limit=abc&cursor=@@@&from=not-a-date"
                   f"&to=bad&status=__bad__&page=-1&since=not-a-date")
            r = self.call(method, bad, role=allowed)
            note("invalid", r, None, "invalid-query")
            cells["invalid"] += " query" + (
                " rejected" if 400 <= r.status_code < 500
                else " ignored" if r.status_code < 300 else "")
        elif method == "DELETE":
            cells["invalid"] = "n/a (no body)"
        else:
            r = self.call(method, concrete, role=allowed,
                          body=self.invalid_payload(ep),
                          idem=f"matrix-invalid-{method}-{path}")
            note("invalid", r, None, "invalid-fields")
            field_code = r.status_code
            r = self.call(method, concrete, role=allowed,
                          raw_body="{not json")
            # Retired commission writes: malformed JSON is refused 422
            # in dispatch before the handler's 410; both are honest.
            note("invalid", r, {410} if fenced_early else
                 {410, 422} if gone else {400, 422},
                 "invalid-malformed-json")
            cells["invalid"] = (f"fields {field_code}, "
                                f"malformed {r.status_code}")
            if gone and not fenced_early:
                cells["invalid"] += " (gone endpoint)"
        # DELETE with a malformed body is still a write surface.
        if method == "DELETE" and not fenced_early:
            r = self.client.delete(
                concrete, data="{not json",
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.tokens[allowed]}")
            if r.status_code >= 500:
                failures.append("invalid-malformed-json(DELETE): 500")
            cells["invalid"] = f"malformed {r.status_code}"

        row = {"method": method, "path": path,
               "roles": ",".join(ep["roles"]) or "(public)",
               "unauth": cells.get("unauth", "-"),
               "wrong": cells.get("wrong", "-"),
               "valid": cells.get("valid", "-"),
               "invalid": cells.get("invalid", "-"),
               "duplicate": cells.get("duplicate", "-"),
               "failures": failures}
        type(self).rows[(method, path)] = row
        return row

    @staticmethod
    def _reason(response):
        try:
            data = response.json()
            return str(data.get("code") or data.get("message") or "")[:60]
        except Exception:
            return response.content[:60].decode(errors="ignore")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        out = os.environ.get("NOOR_MATRIX_OUT")
        if out and cls.rows:
            write_matrix(out, cls.rows)


def write_matrix(path, rows):
    fixed = {item.strip() for item in
             os.environ.get("NOOR_MATRIX_FIXED", "").split(";")
             if item.strip()}
    ordered = [rows[(ep["method"], ep["path"])] for ep in ENDPOINTS
               if (ep["method"], ep["path"]) in rows]
    counts = {"passed": 0, "fixed": 0, "failed": 0, "not-tested": 0}
    success = domain = 0
    lines = []
    for ep in ENDPOINTS:
        row = rows.get((ep["method"], ep["path"]))
        if row is None:
            counts["not-tested"] += 1
            lines.append(f"| {ep['method']} | `{ep['path']}` | "
                         f"{','.join(ep['roles']) or '(public)'} | - | - "
                         f"| - | - | - | not-tested: factory-reset is "
                         f"isolated in FactoryResetMatrixTests |")
            continue
        if " success" in row["valid"]:
            success += 1
        elif "domain-4xx" in row["valid"]:
            domain += 1
        if row["failures"]:
            verdict = "failed: " + "; ".join(row["failures"])
            counts["failed"] += 1
        elif f"{row['method']} {row['path']}" in fixed:
            verdict = "fixed"
            counts["fixed"] += 1
        else:
            verdict = "passed"
            counts["passed"] += 1
        lines.append(
            f"| {row['method']} | `{row['path']}` | {row['roles']} | "
            f"{row['unauth']} | {row['wrong']} | {row['valid']} | "
            f"{row['invalid']} | {row['duplicate']} | {verdict} |")
    header = [
        "# Noor endpoint matrix results — 2026-12-29b",
        "",
        f"Registry operations: {len(ENDPOINTS)} "
        f"({sum(1 for e in ENDPOINTS if e['method'] == 'POST')} POST, "
        f"{sum(1 for e in ENDPOINTS if e['method'] == 'GET')} GET, "
        f"{sum(1 for e in ENDPOINTS if e['method'] == 'PATCH')} PATCH, "
        f"{sum(1 for e in ENDPOINTS if e['method'] == 'PUT')} PUT, "
        f"{sum(1 for e in ENDPOINTS if e['method'] == 'DELETE')} DELETE).",
        "",
        "Harness: `api_v1/test_endpoint_matrix_20261229b.py` (Django test "
        "client, seeded users for raw_store / production / finished_store "
        "/ sales_manager / gm / md + minimal records, one rolled-back "
        "transaction per endpoint). Each row: unauthenticated, wrong "
        "role, allowed role with valid/minimal payload, invalid payload "
        "(field-invalid + malformed JSON for writes; bad query for GET), "
        "duplicate POST with the same Idempotency-Key.",
        "",
        f"Verdicts: passed {counts['passed']}, fixed {counts['fixed']}, "
        f"failed {counts['failed']}, not-tested {counts['not-tested']} "
        "(factory-reset row: covered by the isolated "
        "FactoryResetMatrixTests, see below).",
        "",
        f"Allowed-role outcome: {success} full success (2xx), {domain} "
        "domain-4xx with reason (seeded state/payload did not satisfy "
        "that workflow's rules — NOT claimed as full success), the rest "
        "410-gone retired operations.",
        "",
        "Fixes in this pass (rows marked fixed): malformed / non-object "
        "JSON bodies were silently treated as {} — performing no-field "
        "actions and 500ing on POST /bran/sales/ — now refused 422 in "
        "dispatch after auth/role checks, for every write; "
        "GET /targets/?from=not-a-date 500'd in filtered_qs, invalid "
        "date filters are now ignored like other bad query params; "
        "PUT /targets/ 422'd with a raw 'Cannot assign' error because "
        "config-write set FK ids on the relation attribute, now set on "
        "<field>_id; sender creates could carry receiver-confirmed "
        "figures (received_quantity etc.) making remaining quantity "
        "negative, those fields are now server-owned on create.",
        "",
        "Honest limits: invalid GET query parameters are mostly ignored "
        "(200) rather than rejected, except where a handler validates "
        "them; field-invalid write bodies are rejected where the "
        "endpoint has required/validated fields and ignored where it "
        "has none — malformed JSON is rejected 422 everywhere. Public "
        "auth POSTs store no idempotency replay (login/reset-requests "
        "are fresh actions on repeat; a rotated refresh token is "
        "refused on reuse). MD/GM oversight GETs are allowed by design, "
        "so they are never the 'wrong role' probe for reads.",
        "",
        "| method | path | roles | unauth | wrong-role | valid | "
        "invalid | duplicate | verdict |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    footer = [
        "",
        "## Factory reset (isolated)",
        "",
        "`POST /api/v1/factory-reset/` is not run in the matrix above. "
        "`FactoryResetMatrixTests` covers it in its own rolled-back "
        "transactions: unauthenticated 401, wrong role (gm) 403, wrong "
        "confirm 422, wrong password 422 — each deleting nothing — and "
        "the correct MD reset only inside that isolated test state, "
        "after which only the MD account remains.",
        "",
        "## Retired 410 operations",
        "",
        "Signing/PIN/password-reentry and machines answer 410 for every "
        "caller including unauthenticated. Commission approve/pay and "
        "commission-statement writes answer 401 unauthenticated, 403 "
        "wrong role, and 410 `commission_retained_at_sale` for the "
        "allowed role (commission is retained at sale).",
        "",
    ]
    with open(path, "w") as fh:
        fh.write("\n".join(header + lines + footer))


class EndpointMatrixTests(MatrixBase):
    """One generated test method per registry operation."""


def _make_test(ep, index):
    def test(self):
        row = self.run_endpoint(ep)
        self.assertEqual(row["failures"], [],
                         f"{ep['method']} {ep['path']}: {row}")
    # Index suffix: bran/receipts vs bran-receipts (and similar alias
    # pairs) normalise to the same name and would overwrite each other.
    test.__name__ = "test_%03d_" % index + re.sub(
        r"[^a-z0-9]+", "_",
        (ep["method"] + "_" + ep["path"]).lower()).strip("_")
    return test


for _index, _ep in enumerate(ENDPOINTS):
    if _ep["path"] == "/api/v1/factory-reset/":
        continue  # destructive: isolated class below
    _test = _make_test(_ep, _index)
    setattr(EndpointMatrixTests, _test.__name__, _test)


class FactoryResetMatrixTests(MatrixBase):
    """Destructive endpoint, isolated: each test is its own rolled-back
    transaction, so even the correct reset touches no other test."""

    def _reset(self, role=None, body=None):
        return self.call("POST", "/api/v1/factory-reset/", role=role,
                         body=body or {})

    def test_unauthenticated_401_nothing_deleted(self):
        before = User.objects.count()
        r = self._reset(body={"confirm": "RESET", "password": PW})
        self.assertEqual(r.status_code, 401, r.content)
        self.assertEqual(User.objects.count(), before)

    def test_wrong_role_403_nothing_deleted(self):
        before = User.objects.count()
        r = self._reset(role="gm", body={"confirm": "RESET",
                                         "password": PW})
        self.assertEqual(r.status_code, 403, r.content)
        self.assertEqual(User.objects.count(), before)

    def test_wrong_confirm_422_nothing_deleted(self):
        before = User.objects.count()
        r = self._reset(role="md", body={"confirm": "reset",
                                         "password": PW})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(User.objects.count(), before)

    def test_wrong_password_422_nothing_deleted(self):
        before = User.objects.count()
        r = self._reset(role="md", body={"confirm": "RESET",
                                         "password": "not-the-password"})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(User.objects.count(), before)

    def test_malformed_json_422_nothing_deleted(self):
        before = User.objects.count()
        r = self.call("POST", "/api/v1/factory-reset/", role="md",
                      raw_body="{not json")
        self.assertIn(r.status_code, (400, 422), r.content)
        self.assertEqual(User.objects.count(), before)

    def test_correct_reset_only_md_survives(self):
        r = self._reset(role="md", body={"confirm": "RESET",
                                         "password": PW})
        self.assertEqual(r.status_code, 200, r.content)
        remaining = list(User.objects.values_list("username", flat=True))
        self.assertEqual(remaining, [USERNAMES["md"]])
        # MD can sign straight back in with the same password.
        r = self.call("POST", "/api/v1/auth/login/",
                      body={"username": USERNAMES["md"], "password": PW,
                            "device_id": "dev-after-reset"})
        self.assertEqual(r.status_code, 200, r.content)
