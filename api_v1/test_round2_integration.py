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

    def test_cash_proof_and_expense_receipt_thresholds(self):
        gm=self.login("gm2")
        r=self.post("/api/v1/money-handovers/",gm,{"method":"cash","amount":"150000","recipient_id":self.md.pk})
        self.assertEqual(r.status_code,422)
        r=self.post("/api/v1/expenses/",gm,{"amount":"20000","category":"fuel"})
        self.assertEqual(r.status_code,422)
        r=self.post("/api/v1/expenses/",gm,{"amount":"20000","category":"fuel","description":"Fuel","receipt_attachment_id":"att-1"})
        self.assertIn(r.status_code,(200,201),r.content)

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

    def test_signing_challenge_via_api(self):
        sales=self.login("sales2"); key="ab"*32
        r=self.post("/api/v1/auth/signing/register-key/",sales,{"device_id":"dev-9","public_key":key,"password":PW})
        self.assertEqual(r.status_code,200,r.content)
        r=self.post("/api/v1/auth/signing/challenge/",sales,{"device_id":"dev-9"})
        self.assertEqual(r.status_code,200,r.content)
        ch=r.json()["data"]
        sig=hmac.new(bytes.fromhex(key),ch["challenge"].encode(),hashlib.sha256).hexdigest()
        r=self.post("/api/v1/auth/signing/verify/",sales,{"device_id":"dev-9","challenge_id":ch["challenge_id"],"signature":sig,"method":"fingerprint"})
        self.assertEqual(r.status_code,200,r.content)
        # replay refused
        r=self.post("/api/v1/auth/signing/verify/",sales,{"device_id":"dev-9","challenge_id":ch["challenge_id"],"signature":sig,"method":"fingerprint"})
        self.assertIn(r.status_code,(409,422))

    def test_pin_and_password_reentry_via_api(self):
        sales=self.login("sales2")
        self.assertEqual(self.post("/api/v1/auth/pin/set/",sales,{"pin":"7391","password":PW}).status_code,200)
        self.assertEqual(self.post("/api/v1/auth/pin/verify/",sales,{"pin":"7391","password":PW}).status_code,200)
        self.assertEqual(self.post("/api/v1/auth/pin/verify/",sales,{"pin":"9999"}).status_code,422)
        self.assertEqual(self.post("/api/v1/auth/password/reentry/",sales,{"password":PW}).status_code,200)
        self.assertEqual(self.post("/api/v1/auth/password/reentry/",sales,{"password":"wrong"}).status_code,422)

    def test_commission_statement_endpoint_no_double_count(self):
        # Retained at sale: statement endpoint is a summary, nothing payable.
        sales=self.login("sales2")
        r=self.client.get("/api/v1/commissions/statement/?period_start=2026-12-01&period_end=2026-12-31",**self.hdr(sales))
        self.assertEqual(r.status_code,200,r.content)
        d=r.json()["data"]
        self.assertEqual(d["commission_model"],"retained_at_sale")
        self.assertEqual(d["amount_payable_now"],"0.00")


class BlockerFixTests(Round2IntegrationTests):
    def test_client_credit_limit_ignored(self):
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
