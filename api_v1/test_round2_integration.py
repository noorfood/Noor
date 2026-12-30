import hashlib, hmac, json
from django.test import TestCase
from .models import ApiRecord, Notification
from .tests import make_user, PW

class Round2IntegrationTests(TestCase):
    def setUp(self):
        self.md=make_user("md2","md"); self.sales=make_user("sales2","sales_manager")
        self.gm=make_user("gm2","manager"); self.raw=make_user("raw2","raw_store")
        ApiRecord.objects.create(kind="credit-limits",payload={"default_limit":"500000"})
    def login(self,u):
        r=self.client.post("/api/v1/auth/login/",data=json.dumps({"username":u,"password":PW,"device_id":"dev-9"}),content_type="application/json")
        self.assertEqual(r.status_code,200,r.content); return r.json()["data"]["access"]
    def hdr(self,t,**e):
        h={"HTTP_AUTHORIZATION":f"Bearer {t}"};h.update(e);return h
    def post(self,path,t,body,**e):
        return self.client.post(path,data=json.dumps(body),content_type="application/json",**self.hdr(t,**e))

    def test_credit_limit_422_sm_and_gm_direct_and_md_override_logged(self):
        sales=self.login("sales2")
        r=self.post("/api/v1/reported-sales/",sales,{"customer":"A","credit_amount":"600000","outstanding_balance":"0"})
        self.assertEqual(r.status_code,422);self.assertEqual(r.json()["code"],"credit_limit_exceeded")
        gm=self.login("gm2")
        r=self.post("/api/v1/direct-sales/",gm,{"customer":"A","payment_type":"credit","amount":"600000"})
        self.assertEqual(r.status_code,422)
        # non-MD override forbidden
        r=self.post("/api/v1/reported-sales/",sales,{"credit_amount":"600000","credit_override":True})
        self.assertEqual(r.status_code,403)
        # Owner 2026-12-25: MD never submits operational records, so the
        # old MD credit-override sale path is closed (403).
        md=self.login("md2")
        r=self.post("/api/v1/direct-sales/",md,{"credit_amount":"600000","credit_override":True,"override_reason":"MD approved","material_type":"maize","qty_sold":10,"unit_price":"9000","total_sale_value":"90000","payment_type":"partial","balance":"600000","recorded_by":self.gm.pk})
        self.assertEqual(r.status_code,403,r.content)

    def test_large_cash_and_large_expense_need_no_photo(self):
        # No cash-proof gate and no expense receipt gate: large
        # cash and a large MD expense both save with no photo.
        from decimal import Decimal
        from bag_stock.models import SalesManagerStock
        from pricing.models import CommissionConfig, PriceConfig
        PriceConfig.objects.create(channel="sales_manager",material_type="maize",product_size="10kg",price_per_unit=Decimal("9000"),effective_from="2026-01-01",created_by=self.md)
        CommissionConfig.objects.create(channel="sales_team",material_type="maize",product_size="10kg",commission_pct=Decimal("10"),effective_from="2026-01-01",created_by=self.md)
        SalesManagerStock.objects.create(officer=self.sales,material="maize",pack_size_kg=10,packs=20)
        sales=self.login("sales2")
        r=self.post("/api/v1/reported-sales/",sales,{"material":"maize","packs":20,"customer_name":"Cash Buyer"})
        self.assertEqual(r.status_code,201,r.content)
        r=self.post("/api/v1/money-handovers/",sales,{"method":"cash","amount":"150000","recipient_id":self.gm.pk})
        self.assertEqual(r.status_code,201,r.content)
        gm=self.login("gm2")
        # Sarah 2026-12-30: GM cannot record expenses at all.
        r=self.post("/api/v1/expenses/",gm,{"amount":"20000","category":"fuel","description":"Fuel","receipt_attachment_id":"att-1"})
        self.assertEqual(r.status_code,403)
        md=self.login("md2")
        # Large expense, no photo: succeeds and is complete.
        r=self.post("/api/v1/expenses/",md,{"amount":"20000","category":"fuel","description":"Fuel"})
        self.assertIn(r.status_code,(200,201),r.content)
        self.assertEqual(r.json()["data"]["status"],"approved")
        self.assertEqual(r.json()["data"]["status_label"],"Complete")
        # Large expense with a photo attached: also succeeds, kept.
        from .models import Attachment
        att=Attachment.objects.create(filename="receipt.jpg",owner_id=self.md.pk)
        r=self.post("/api/v1/expenses/",md,{"amount":"75000","category":"fuel","description":"Fuel","attachment_id":str(att.pk)})
        self.assertIn(r.status_code,(200,201),r.content)
        self.assertEqual(r.json()["data"]["attachment_id"],str(att.pk))
        # GM still sees nothing.
        r=self.client.get("/api/v1/expenses/",**self.hdr(gm))
        self.assertEqual(r.status_code,403)

    def test_limits_only_two_fields_stripped_keys_not_stored(self):
        md=self.login("md2")
        r=self.client.put("/api/v1/credit-limits/",data=json.dumps(
            {"aged_days":3,"default_limit":"500000",
             "cash_proof_above":"1","md_approval_above":"1",
             "credit_limit":"1","anything_else":"x"}),
            content_type="application/json",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)
        rec=ApiRecord.objects.filter(kind="credit-limits").order_by("-id").first()
        self.assertEqual(rec.payload,{"aged_days":3,"default_limit":"500000"})
        r=self.client.get("/api/v1/credit-limits/",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)
        self.assertNotIn("cash_proof_above",r.content.decode())
        self.assertNotIn("md_approval_above",r.content.decode())
        # Zero default limit (app allowZero) is accepted, not 422.
        r=self.client.put("/api/v1/credit-limits/",data=json.dumps(
            {"aged_days":3,"default_limit":"0"}),
            content_type="application/json",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)

    def test_customer_own_limit_ignored_default_limit_governs(self):
        sales=self.login("sales2")
        # A customer's own (small) limit no longer exists: it is
        # stripped on create and a sale above it but within the
        # default limit (500000) succeeds.
        r=self.post("/api/v1/customers/",sales,
                    {"name":"Own Limit Buyer","phone":"0809",
                     "credit_limit":"5"})
        self.assertIn(r.status_code,(200,201),r.content)
        cid=r.json()["data"]["id"]
        rec=ApiRecord.objects.get(pk=cid)
        self.assertNotIn("credit_limit",rec.payload)
        from decimal import Decimal
        from bag_stock.models import SalesManagerStock
        from pricing.models import CommissionConfig, PriceConfig
        PriceConfig.objects.create(channel="sales_manager",material_type="maize",product_size="10kg",price_per_unit=Decimal("9000"),effective_from="2026-01-01",created_by=self.md)
        CommissionConfig.objects.create(channel="sales_team",material_type="maize",product_size="10kg",commission_pct=Decimal("10"),effective_from="2026-01-01",created_by=self.md)
        SalesManagerStock.objects.create(officer=self.sales,material="maize",pack_size_kg=10,packs=5)
        r=self.post("/api/v1/reported-sales/",sales,
                    {"material":"maize","pack_size_kg":"10","packs":1,
                     "unit_price":"9000","total":"9000",
                     "customer_id":cid,"buyer":"Own Limit Buyer",
                     "credit_amount":"6000","outstanding_balance":"0"})
        self.assertIn(r.status_code,(200,201),r.content)
        # A customer's own (huge) limit cannot raise the default:
        # credit past the default limit is still blocked.
        r=self.post("/api/v1/reported-sales/",sales,
                    {"customer":"Own Limit Buyer","credit_limit":"99999999",
                     "credit_amount":"600000","outstanding_balance":"0"})
        self.assertEqual(r.status_code,422,r.content)
        self.assertEqual(r.json()["code"],"credit_limit_exceeded")

    def test_aged_flag_from_late_after_days(self):
        from datetime import timedelta
        from django.utils import timezone
        from bag_stock.models import ProductionTransfer
        md=self.login("md2")
        r=self.client.put("/api/v1/credit-limits/",data=json.dumps(
            {"aged_days":3,"default_limit":"500000"}),
            content_type="application/json",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)
        old=ProductionTransfer.objects.create(
            date=timezone.localdate()-timedelta(days=5),
            material="maize",bags=5,sent_by=self.raw,
            recipient=self.gm,status="pending")
        r=self.client.get("/api/v1/oversight/aged/",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)
        fig=r.json()["data"]["figures"]
        self.assertEqual(fig["aged_days"],3)
        self.assertGreaterEqual(fig["aged_total"],1)
        # Raising "late after" past the item's age clears the flag.
        r=self.client.put("/api/v1/credit-limits/",data=json.dumps(
            {"aged_days":10,"default_limit":"500000"}),
            content_type="application/json",**self.hdr(md))
        self.assertEqual(r.status_code,200,r.content)
        r=self.client.get("/api/v1/oversight/aged/",**self.hdr(md))
        fig=r.json()["data"]["figures"]
        self.assertEqual(fig["aged_days"],10)
        self.assertEqual(fig["aged_total"],0)

    def test_action_parent_not_found_and_invalid_transition(self):
        sales=self.login("sales2")
        r=self.post("/api/v1/sales-handovers/99999/accept/",sales,{})
        self.assertEqual(r.status_code,404)

    def test_sync_replay_real_endpoint_duplicate(self):
        sales=self.login("sales2")
        item={"client_id":"c1","idempotency_key":"sync-1","method":"POST","endpoint":"/api/v1/customers/","body":{"name":"Sync Cust","phone":"0802"}}
        r=self.post("/api/v1/sync/",sales,{"items":[item]})
        self.assertEqual(r.status_code,201,r.content)
        self.assertEqual(r.json()["data"]["results"][0]["status"],"accepted")
        self.assertEqual(ApiRecord.objects.filter(kind="customers").count(),1)
        r=self.post("/api/v1/sync/",sales,{"items":[item]})
        self.assertEqual(r.json()["data"]["results"][0]["status"],"duplicate")
        self.assertEqual(ApiRecord.objects.filter(kind="customers").count(),1)

    def test_signing_endpoints_are_gone(self):
        sales=self.login("sales2")
        for path,body in [
            ("/api/v1/auth/signing/register-key/",{"device_id":"dev-9","public_key":"ab"*32}),
            ("/api/v1/auth/signing/challenge/",{"device_id":"dev-9"}),
            ("/api/v1/auth/signing/verify/",{"signature":"bad"}),
            ("/api/v1/auth/pin/set/",{"pin":"7391"}),
            ("/api/v1/auth/pin/verify/",{"pin":"9999"}),
            ("/api/v1/auth/password/reentry/",{"password":"wrong"})]:
            r=self.post(path,sales,body)
            self.assertEqual(r.status_code,410,(path,r.content))
            self.assertEqual(r.json()["code"],"signing_removed")
            self.assertEqual(r.json()["fields"],{})
            self.assertTrue(r.json()["request_id"])

    def test_commission_statement_endpoint_no_double_count(self):
        # Retained at sale: statement endpoint is a summary, nothing payable.
        sales=self.login("sales2")
        r=self.client.get("/api/v1/commissions/statement/?period_start=2026-12-01&period_end=2026-12-31",**self.hdr(sales))
        self.assertEqual(r.status_code,200,r.content)
        d=r.json()["data"]
        self.assertEqual(d["commission_model"],"retained_at_sale")
        self.assertEqual(d["amount_payable_now"],"0.00")


class BlockerFixTests(Round2IntegrationTests):
    def test_client_credit_limit_ignored_default_governs(self):  # own/client limit cannot raise default
        gm=self.login("gm2")
        r=self.post("/api/v1/direct-sales/",gm,{"credit_amount":"900000","credit_limit":"99999999"})
        self.assertEqual(r.status_code,422)
    def test_attachment_requires_real_file(self):
        gm=self.login("gm2")
        r=self.post("/api/v1/attachments/",gm,{"filename":"x.jpg","content_type":"image/jpeg","size_bytes":10})
        self.assertEqual(r.status_code,422)
    def test_device_secret_not_serialized(self):
        sales=self.login("sales2")
        r=self.client.get("/api/v1/devices/me/",**self.hdr(sales))
        self.assertNotIn("public_key",r.content.decode())
    def test_staff_list_scoped(self):
        sales=self.login("sales2")
        r=self.client.get("/api/v1/staff/",**self.hdr(sales))
        self.assertEqual(r.status_code,403)
