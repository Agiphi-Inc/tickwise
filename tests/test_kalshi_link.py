"""Kalshi account linking end to end against a mock Kalshi: self-host only, PKCE, sealed tokens,
rotation persisted, live broker uses the bearer token, unlink revokes and returns bots to paper."""
import json
import re
import unittest
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from helpers import OWNER_PASSWORD, FakeMarketData, needs_hosted, settings
from tickwise.crypto import SecretBox

OAUTH = {"KALSHI_OAUTH_CLIENT_ID": "cid", "KALSHI_OAUTH_AUTHORIZE_URL": "https://kalshi.test/oauth/authorize",
         "KALSHI_OAUTH_TOKEN_URL": "https://kalshi.test/oauth/token",
         "KALSHI_OAUTH_REVOKE_URL": "https://kalshi.test/oauth/revoke"}


class MockKalshi:
    def __init__(self):
        self.posts, self.n = [], 0

    def post(self, url, data=None, json=None):
        self.posts.append((url, dict(data or {})))
        body = {}
        if url.endswith("/token"):
            self.n += 1
            body = {"access_token": f"a{self.n}", "refresh_token": f"r{self.n}", "expires_in": 1200}
        return type("R", (), {"status_code": 200, "json": lambda s: body})()

    def request(self, method, url, headers=None, json=None):
        body = {"balance": 49855} if url.endswith("/balance") else {"settlements": []}
        return type("R", (), {"status_code": 200, "content": b"{}", "json": lambda s: body})()


class Linking(unittest.TestCase):
    def app(self, **extra):
        from tickwise.web import create_app
        self.http = MockKalshi()
        self.s = settings(mode="selfhost", **{**OAUTH, **extra})
        self.app = create_app(self.s, http=self.http)
        self.client = TestClient(self.app, base_url="https://tickwise.test")
        self.client.post("/login", data={"password": OWNER_PASSWORD})
        return self.client

    def link(self):
        r = self.client.get("/app/kalshi/link", follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        return r, q

    def test_flow_stores_sealed_tokens_and_never_plaintext(self):
        c = self.app()
        r, q = self.link()
        self.assertEqual(r.status_code, 303)
        self.assertEqual((q["code_challenge_method"][0], q["scope"][0]), ("S256", "read::portfolio write::trade"))
        done = c.get("/kalshi/oauth/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
        self.assertEqual(done.status_code, 303)
        exchange = self.http.posts[0][1]
        self.assertEqual((exchange["grant_type"], exchange["code"]), ("authorization_code", "abc"))
        self.assertTrue(exchange["code_verifier"])
        row = self.app.state.db.oauth_link(self.app.state.db.ensure_local_tenant())
        self.assertNotIn('"access_token": "a1"', row["tokens_sealed"])
        self.assertNotIn('"refresh_token": "r1"', row["tokens_sealed"])
        self.assertEqual(json.loads(self.app.state.box.open(row["tokens_sealed"]))["refresh_token"], "r1")

    def test_bad_state_saves_nothing(self):
        c = self.app()
        self.link()
        c.get("/kalshi/oauth/callback", params={"code": "abc", "state": "forged"}, follow_redirects=False)
        self.assertEqual(self.http.posts, [])
        self.assertIsNone(self.app.state.db.oauth_link(self.app.state.db.ensure_local_tenant()))

    def test_unlink_revokes_and_deletes(self):
        c = self.app()
        _, q = self.link()
        c.get("/kalshi/oauth/callback", params={"code": "abc", "state": q["state"][0]})
        page = c.get("/app/kalshi")
        self.assertIn("Unlink", page.text)
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)
        c.post("/app/kalshi/unlink", data={"csrf": csrf})
        self.assertTrue(self.http.posts[-1][0].endswith("/revoke"))
        self.assertIsNone(self.app.state.db.oauth_link(self.app.state.db.ensure_local_tenant()))

    def test_off_without_kalshi_values(self):
        c = self.app(KALSHI_OAUTH_CLIENT_ID="")
        self.assertEqual(c.get("/app/kalshi/link", follow_redirects=False).status_code, 404)
        self.assertFalse(settings(mode="hosted", **OAUTH).oauth_ready)

    @needs_hosted
    def test_off_in_hosted_mode(self):
        from tickwise.web import create_app
        hosted = TestClient(create_app(settings(mode="hosted", **OAUTH), http=MockKalshi()), base_url="https://tickwise.test")
        r = hosted.get("/app/kalshi/link", follow_redirects=False)        # not signed in: bounced home, never to Kalshi
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/"))

    @needs_hosted
    def test_hosted_startup_purges_any_link(self):
        from tickwise.db import Database
        from tickwise.web import create_app
        s = settings(mode="hosted", **OAUTH)
        db = Database(s.database_path)
        t = db.upsert_tenant_for_slack("T1", "ws")
        db.save_oauth_link(t, "sealed", 1.0)
        create_app(s, http=MockKalshi())
        self.assertIsNone(db.oauth_link(t))

    def test_live_broker_uses_bearer_and_persists_rotation(self):
        from tickwise.alerts import Alerter  # noqa: F401
        from tickwise.engine import EngineContext
        from tickwise.kalshi_oauth import linked_session, make_oauth, store_tokens
        self.app(TICKWISE_LIVE_TRADING_ENABLED="true")
        db, box = self.app.state.db, self.app.state.box
        tid = db.ensure_local_tenant()
        tokens = {"access_token": "a0", "refresh_token": "r0", "access_expires_at": 1e12, "refreshed_at": 0}
        import time
        tokens["refreshed_at"] = time.time()
        store_tokens(db, box, tid, tokens)
        oauth = make_oauth(self.s, self.http, clock=lambda: time.time() + 2000)     # access token "expired"
        session = linked_session(db, box, oauth, tid)
        tokens["access_expires_at"] = time.time() + 10
        session.tokens["access_expires_at"] = time.time() + 10
        self.assertEqual(session.access_token(), "a1")
        saved = json.loads(box.open(db.oauth_link(tid)["tokens_sealed"]))
        self.assertEqual(saved["refresh_token"], "r1")          # the rotated token is on disk
        from tickwise.kalshi import BearerClient
        client = BearerClient("https://api.test/trade-api/v2", session)
        self.assertEqual(client._headers("GET", "/portfolio/balance")["Authorization"], "Bearer a1")

    def test_overview_and_reconcile_work_with_oauth_link(self):
        c = self.app()
        _, q = self.link()
        c.get("/kalshi/oauth/callback", params={"code": "abc", "state": q["state"][0]})
        ov = c.get("/app")
        self.assertIn("linked", ov.text)
        self.assertIn("$498.55", ov.text)
        self.assertIn("/app/reconcile", ov.text)
        rec = c.get("/app/reconcile")
        self.assertEqual(rec.status_code, 200)
        self.assertNotIn("Connect a Kalshi key", rec.text)

    @needs_hosted
    def test_hosted_oauth_requires_terms_paid_plan_and_never_allows_raw_keys(self):
        from tickwise.config import config_errors
        from tickwise.web import create_app
        bad = settings(mode="hosted", TICKWISE_OAUTH_TRADING_ENABLED="true", **OAUTH)
        self.assertTrue(config_errors(bad))                      # refuses without billing_terms_approved

        s = settings(mode="hosted", TICKWISE_OAUTH_TRADING_ENABLED="true",
                     TICKWISE_BILLING_TERMS_APPROVED="2026-12-17",
                     TICKWISE_BILLING="test", TICKWISE_ENGINE_ISOLATION="tenant",
                     STRIPE_SECRET_KEY="sk_test_123", STRIPE_WEBHOOK_SECRET="whsec_test",
                     STRIPE_PRICE_PRO="price_pro", STRIPE_PRICE_TEAM="price_team", **OAUTH)
        app = create_app(s, http=MockKalshi())
        tid = app.state.db.upsert_tenant_for_slack("T9", "ws")
        c = TestClient(app, base_url="https://tickwise.test")
        c.cookies.set("tw_session", app.state.signer.session_cookie(tid, "U1"))

        # Free plan sees upgrade prompt instead of Link Kalshi, and /app/kalshi/link redirects to Pro billing.
        page = c.get("/app/kalshi")
        self.assertIn("Upgrade to Pro", page.text)
        self.assertNotIn("Private key (PEM)", page.text)
        r = c.get("/app/kalshi/link", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/app/billing?plan=pro&msg="))

        # Pro plan gets Link Kalshi, never raw API key form.
        app.state.billing._save(tid, plan="pro", status="active", stripe_customer="cus_1", stripe_subscription="sub_1")
        page2 = c.get("/app/kalshi")
        self.assertIn("Link Kalshi", page2.text)
        self.assertNotIn("Private key (PEM)", page2.text)
        r2 = c.get("/app/kalshi/link", follow_redirects=False)
        self.assertEqual(r2.status_code, 303)
        self.assertTrue(r2.headers["location"].startswith("https://kalshi.test/oauth/authorize"))

        # Engine build_context in hosted OAuth mode keeps OAuth links and live bots (only purges raw keys).
        from tickwise.engine import build_context
        from tickwise.kalshi_oauth import store_tokens
        from tickwise.rules import PriceBandRule
        store_tokens(app.state.db, app.state.box, tid, {"access_token": "a", "refresh_token": "r", "access_expires_at": 1e12, "refreshed_at": 1e12})
        bid = app.state.db.create_bot(tid, "live-oauth", "KXBTC15M", PriceBandRule().model_dump(), "u")
        app.state.db.set_bot_mode(tid, bid, "live", "u")
        build_context(s)
        self.assertIsNotNone(app.state.db.oauth_link(tid))
        self.assertEqual(app.state.db.bot(tid, bid)["mode"], "live")
        from tickwise.risk import entry_block
        self.assertIsNone(entry_block(app.state.db, s, app.state.db.tenant(tid),
                                      app.state.db.bot(tid, bid), PriceBandRule(), 1.0, 100.0))


if __name__ == "__main__":
    unittest.main()
