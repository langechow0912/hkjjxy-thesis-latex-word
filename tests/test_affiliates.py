import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from core import affiliates
from web import app as web


class AffiliateAdminTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "ALIPAY_ORDER_DB": os.path.join(self.temp.name, "orders.sqlite3"),
            "AFFILIATE_PROOF_DIR": os.path.join(self.temp.name, "proofs"),
        })
        self.env.start()
        self.auth = patch.multiple(web, AFFILIATE_ADMIN_ON=False,
                                  AFFILIATE_ADMIN_USER="admin", AFFILIATE_ADMIN_PASS="secret")
        self.auth.start()
        self.client = TestClient(web.app)

    def tearDown(self):
        self.auth.stop()
        self.env.stop()
        self.temp.cleanup()

    def test_admin_shell_is_public_but_api_requires_a_token(self):
        self.assertEqual(self.client.get("/admin/affiliates").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/affiliates").status_code, 401)
        self.assertEqual(self.client.get("/api/admin/service-orders.csv").status_code, 401)

    def test_service_order_csv_accepts_token_or_basic_auth(self):
        token = self.client.post("/api/admin/auth/register", json={"name": "管理员"}).json()["access_token"]
        token_response = self.client.get("/api/admin/service-orders.csv",
                                         headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(token_response.status_code, 200)
        self.assertIn("text/csv", token_response.headers["content-type"])
        self.assertIn("推广员", token_response.content.decode("utf-8-sig"))

        web.AFFILIATE_ADMIN_ON = True
        try:
            self.assertEqual(self.client.get("/api/admin/service-orders.csv",
                                             headers={"Authorization": f"Bearer {token}"}).status_code, 401)
            basic_response = self.client.get("/api/admin/service-orders.csv", auth=("admin", "secret"))
            self.assertEqual(basic_response.status_code, 200)
            self.assertIn("订单号", basic_response.content.decode("utf-8-sig"))
        finally:
            web.AFFILIATE_ADMIN_ON = False

    def test_local_first_admin_registration_issues_a_bearer_token_once(self):
        registered = self.client.post("/api/admin/auth/register", json={"name":"本地管理员"})
        self.assertEqual(registered.status_code, 200)
        token = registered.json()["access_token"]
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(self.client.post("/api/admin/auth/register", json={}).status_code, 409)
        verify = self.client.post("/api/admin/auth/verify", headers={"Authorization":f"Bearer {token}"})
        self.assertTrue(verify.json()["valid"])
        response = self.client.get("/api/admin/affiliates", headers={"Authorization":f"Bearer {token}"})
        self.assertEqual(response.status_code, 200)
        conn = affiliates._connect()
        try:
            stored = conn.execute("SELECT token_hash FROM affiliate_admin_tokens").fetchone()["token_hash"]
            self.assertNotEqual(stored, token)
        finally:
            conn.close()

    def test_admin_registration_rejects_non_loopback_requests(self):
        with patch.object(web, "ipaddress") as ipaddress_mock:
            ipaddress_mock.ip_address.return_value.is_loopback = False
            response = self.client.post("/api/admin/auth/register", json={"name":"外部"},
                                        headers={"X-Forwarded-For":"198.51.100.10"})
        self.assertEqual(response.status_code, 403)

    def test_authenticated_admin_can_create_affiliate(self):
        web.AFFILIATE_ADMIN_ON = True
        try:
            response = self.client.post("/api/admin/affiliates", auth=("admin", "secret"), json={
                "name": "页面测试", "email": "test@example.com", "code": "PAGEAFF", "commission_rate": 12.5,
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["code"], "PAGEAFF")
            self.assertEqual(self.client.get("/admin/affiliates", auth=("admin", "secret")).status_code, 200)
            coupon = self.client.post("/api/admin/coupons", auth=("admin", "secret"), json={
                "code": "SCHOOL5", "discount_kind": "fixed", "discount_value": 5,
                "school_key": "school:hkjjxy", "max_uses": 5,
            })
            self.assertEqual(coupon.status_code, 200)
            self.assertEqual(coupon.json()["school_key"], "school:hkjjxy")
        finally:
            web.AFFILIATE_ADMIN_ON = False

    def test_promoter_requests_withdrawal_and_admin_registers_transfer_proof(self):
        affiliate = affiliates.create_affiliate("提现测试", code="WITHDRAW")
        conn = affiliates._connect()
        try:
            conn.execute("""INSERT INTO affiliate_commissions
                (order_no,affiliate_id,campaign,basis_cents,commission_bps,amount_cents,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,1,1)""",
                ("LP261023123456WITHDRAW", affiliate["id"], "", 2999, 1000, 500, "approved"))
            conn.commit()
        finally:
            conn.close()
        portal = self.client.get("/api/affiliate/me", headers={"Authorization": f"Bearer {affiliate['portal_token']}"})
        self.assertEqual(portal.status_code, 200)
        self.assertEqual(portal.json()["available_cents"], 500)
        request = self.client.post("/api/affiliate/withdrawals",
            headers={"Authorization": f"Bearer {affiliate['portal_token']}"},
            json={"payout_info": "支付宝 account@example.com"})
        self.assertEqual(request.status_code, 200)
        withdrawal_id = request.json()["id"]
        web.AFFILIATE_ADMIN_ON = True
        try:
            headers = {"Authorization": "Basic YWRtaW46c2VjcmV0"}
            review = self.client.patch(f"/api/admin/withdrawals/{withdrawal_id}",
                headers=headers, json={"status": "approved"})
            self.assertEqual(review.status_code, 200)
            png = b"\x89PNG\r\n\x1a\nproof"
            paid = self.client.post(f"/api/admin/withdrawals/{withdrawal_id}/paid", headers=headers,
                data={"payout_ref": "manual-987"}, files={"proof": ("receipt.png", png, "image/png")})
            self.assertEqual(paid.status_code, 200)
            self.assertEqual(paid.json()["status"], "paid")
            proof = self.client.get(f"/api/admin/withdrawals/{withdrawal_id}/proof", headers=headers)
            self.assertEqual(proof.content, png)
        finally:
            web.AFFILIATE_ADMIN_ON = False

    def test_referral_redirect_sets_cookie_and_records_campaign_click(self):
        affiliates.create_affiliate("推广员", code="CLICKAFF")
        response = self.client.get("/r/CLICKAFF?campaign=summer", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(response.cookies["affiliate_ref"], "CLICKAFF")
        conn = affiliates._connect()
        try:
            row = conn.execute("SELECT campaign FROM affiliate_clicks").fetchone()
            self.assertEqual(row["campaign"], "summer")
        finally:
            conn.close()

    def test_coupon_quote_and_checkout_use_job_school_and_referral_cookie(self):
        affiliates.create_affiliate("下单归因", code="ORDERREF")
        coupon = affiliates.create_coupon("LOCAL5", "fixed", 5, school_key="school:hkjjxy")
        web.JOBS["j-test-coupon"] = {"id":"j-test-coupon", "kind":"school", "state":"done",
                                     "name":"测试论文", "school_key":"school:hkjjxy"}
        try:
            self.client.get("/r/ORDERREF?campaign=launch", follow_redirects=False)
            with patch.object(web.alipay, "public_status", return_value={"amount_cents":2999,"enabled":True}):
                quote = self.client.post("/api/format/jobs/j-test-coupon/coupon", json={"code":"LOCAL5"})
                self.assertEqual(quote.status_code, 200)
                self.assertEqual(quote.json()["amount_cents"], 2499)
                with patch.object(web.alipay, "create_order", return_value={
                    "out_trade_no":"LP-test", "status":"WAIT_BUYER_PAY", "amount_cents":2499,
                    "list_price_cents":2999, "discount_cents":500, "coupon_code":coupon["code"],
                }) as create_order:
                    result = self.client.post("/api/format/jobs/j-test-coupon/payment", json={"coupon_code":"LOCAL5"})
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()["discount_cents"], 500)
                    self.assertEqual(create_order.call_args.args[2:], ("ORDERREF", "launch", "LOCAL5", "school:hkjjxy"))
        finally:
            web.JOBS.pop("j-test-coupon", None)

    def _order(self, affiliate, amount=10000):
        return {"out_trade_no": "LP-T1", "affiliate_id": affiliate["id"],
                "affiliate_bps": round(affiliate["commission_rate"] * 100),
                "amount_cents": amount, "affiliate_campaign": ""}

    def _settle(self, order):
        conn = affiliates._connect()
        try:
            affiliates.settle_paid_order(conn, order)
            conn.commit()
            return [dict(r) for r in conn.execute(
                "SELECT order_no,affiliate_id,amount_cents,commission_bps FROM affiliate_commissions ORDER BY id")]
        finally:
            conn.close()

    def test_two_level_commission_splits_difference_to_parent(self):
        parent = affiliates.create_affiliate("上级", code="PARENT1", commission_rate=20)
        sub = affiliates.create_sub_affiliate(parent["id"], "下级", code="CHILD1", commission_rate=12)
        self.assertEqual(sub["parent_id"], parent["id"])
        rows = self._settle(self._order(sub))
        self.assertEqual([(r["affiliate_id"], r["amount_cents"]) for r in rows],
                         [(sub["id"], 1200), (parent["id"], 800)])
        self.assertEqual(rows[1]["order_no"], "LP-T1#L2")

    def test_same_rate_or_top_level_order_has_no_override(self):
        parent = affiliates.create_affiliate("上级", code="PARENT2", commission_rate=20)
        sub = affiliates.create_sub_affiliate(parent["id"], "下级", code="CHILD2", commission_rate=20)
        self.assertEqual(len(self._settle(self._order(sub))), 1)

    def test_sub_rate_cannot_exceed_parent_and_only_two_levels(self):
        parent = affiliates.create_affiliate("上级", code="PARENT3", commission_rate=10)
        with self.assertRaises(ValueError):
            affiliates.create_sub_affiliate(parent["id"], "超标", commission_rate=10.5)
        sub = affiliates.create_sub_affiliate(parent["id"], "下级", commission_rate=5)
        with self.assertRaises(ValueError):
            affiliates.create_sub_affiliate(sub["id"], "三级", commission_rate=1)

    def test_portal_sub_affiliate_endpoints(self):
        parent = affiliates.create_affiliate("上级", code="PARENT4", commission_rate=15)
        headers = {"Authorization": f"Bearer {parent['portal_token']}"}
        self.assertTrue(self.client.get("/api/affiliate/me", headers=headers).json()["can_recruit"])
        created = self.client.post("/api/affiliate/subs", headers=headers,
                                   json={"name": "渠道A", "commission_rate": 8})
        self.assertEqual(created.status_code, 200)
        sub_headers = {"Authorization": f"Bearer {created.json()['portal_token']}"}
        self.assertFalse(self.client.get("/api/affiliate/me", headers=sub_headers).json()["can_recruit"])
        self.assertEqual(self.client.post("/api/affiliate/subs", headers=sub_headers,
                                          json={"name": "三级", "commission_rate": 1}).status_code, 400)
        self.assertEqual(len(self.client.get("/api/affiliate/subs", headers=headers).json()["subs"]), 1)
        too_high = self.client.patch(f"/api/affiliate/subs/{created.json()['id']}", headers=headers,
                                     json={"commission_rate": 16})
        self.assertEqual(too_high.status_code, 400)
        stopped = self.client.patch(f"/api/affiliate/subs/{created.json()['id']}", headers=headers,
                                    json={"active": False})
        self.assertFalse(stopped.json()["active"])


if __name__ == "__main__":
    unittest.main()
