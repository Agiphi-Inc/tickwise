"""Hosted (paper-only, Slack sign-in) versus self-hosted (one owner, password, own key)."""
import unittest

from fastapi.testclient import TestClient

from helpers import OWNER_PASSWORD, FakeMarketData, rsa_pem, settings, needs_hosted
from tickwise.alerts import Alerter
from tickwise.auth import PasswordGate, hash_password, verify_password
from tickwise.config import config_errors
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import EngineContext, Supervisor, build_context
from tickwise.rules import PriceBandRule
from tickwise.web import create_app

HOOK = "https://hooks.slack.com/services/T000/B000/abcDEF123"


class FakeHTTP:
    def __init__(self, answer="ok", status=200):
        self.answer, self.status, self.posts = answer, status, []

    def post(self, url, json=None, data=None):
        self.posts.append((url, json))
        return type("R", (), {"status_code": self.status, "text": self.answer, "json": lambda self_: {}})()


class Passwords(unittest.TestCase):
    def test_hash_round_trip_and_minimum_length(self):
        h = hash_password("a long enough password")
        self.assertTrue(verify_password("a long enough password", h))
        self.assertFalse(verify_password("a long enough passworD", h))
        self.assertFalse(verify_password("anything", "not-a-hash"))
        self.assertNotIn("a long enough password", h)
        with self.assertRaises(ValueError):
            hash_password("short")

    def test_gate_slows_repeated_failures(self):
        now = [1000.0]
        gate = PasswordGate(clock=lambda: now[0])
        for _ in range(PasswordGate.FREE_TRIES):
            self.assertEqual(gate.wait_seconds("1.2.3.4"), 0)
            gate.failed("1.2.3.4")
        self.assertGreater(gate.wait_seconds("1.2.3.4"), 0)
        self.assertEqual(gate.wait_seconds("5.6.7.8"), 0)            # other addresses unaffected
        now[0] += PasswordGate.WINDOW + 1
        self.assertEqual(gate.wait_seconds("1.2.3.4"), 0)


class HostedIsPaperOnly(unittest.TestCase):
    def test_live_switch_is_refused_at_startup(self):
        s = settings(mode="hosted", TICKWISE_LIVE_TRADING_ENABLED="true")
        self.assertTrue(any("not allowed in hosted mode" in e for e in config_errors(s)))
        with self.assertRaises(SystemExit):
            create_app(s, http=FakeHTTP())
        with self.assertRaises(SystemExit):
            build_context(s)

    @needs_hosted

    def test_stored_keys_are_purged_and_live_bots_returned_to_paper(self):
        s = settings(mode="hosted")
        db, box = Database(s.database_path), SecretBox(s.master_key)
        t = db.upsert_tenant_for_slack("T", "T")
        db.save_kalshi_credentials(t, box.seal("K"), box.seal("P"), "••K", "x")
        bot_id = db.create_bot(t, "b", "KXTEST", PriceBandRule().model_dump(), "x")
        db.set_bot_mode(t, bot_id, "live", "x")
        db.set_bot_enabled(t, bot_id, True, "x")
        create_app(s, http=FakeHTTP())
        self.assertIsNone(db.kalshi_credentials(t))
        bot = db.bot(t, bot_id)
        self.assertEqual((bot["mode"], bot["enabled"]), ("paper", False))

    def test_engine_never_builds_a_live_broker(self):
        s = settings(mode="hosted")
        db, box = Database(s.database_path), SecretBox(s.master_key)
        t = db.upsert_tenant_for_slack("T", "T")
        broker, reason = EngineContext(s, db, box, FakeMarketData(), None, None).broker_for(
            db.tenant(t), {"mode": "live", "live_confirmed_at": 1.0, "id": "b"})
        self.assertIsNone(broker)
        self.assertIn("self-hosted", reason)

    @needs_hosted

    def test_password_login_does_not_exist(self):
        client = TestClient(create_app(settings(mode="hosted"), http=FakeHTTP()), base_url="https://tickwise.test")
        self.assertEqual(client.post("/login", data={"password": OWNER_PASSWORD}).status_code, 404)
        self.assertEqual(client.get("/app/alerts", follow_redirects=False).status_code, 303)


class SelfHost(unittest.TestCase):
    def setUp(self):
        self.s = settings(mode="selfhost")
        self.http = FakeHTTP()
        self.app = create_app(self.s, http=self.http)
        self.db = self.app.state.db
        self.client = TestClient(self.app, base_url="https://tickwise.test")

    def sign_in(self):
        res = self.client.post("/login", data={"password": OWNER_PASSWORD})
        self.assertIn("/app", str(res.url))
        return self.app.state.signer.csrf_token(self.client.cookies.get("tw_session"))

    def test_needs_a_password_hash_to_start(self):
        s = settings(mode="selfhost", TICKWISE_ADMIN_PASSWORD_HASH=" ")
        s = s.__class__(**{**s.__dict__, "admin_password_hash": ""})
        with self.assertRaises(SystemExit):
            create_app(s, http=FakeHTTP())

    def test_password_sign_in_and_no_slack_endpoints(self):
        self.assertIn('type="password"', self.client.get("/").text)
        self.assertEqual(self.client.get("/app", follow_redirects=False).status_code, 303)
        res = self.client.post("/login", data={"password": "wrong password here"})
        self.assertIn("Wrong password", res.text)
        self.assertIsNone(self.client.cookies.get("tw_session"))
        self.sign_in()
        page = self.client.get("/app")
        self.assertEqual(page.status_code, 200)
        self.assertIn("real-money trading is off", page.text)
        for path in ("/slack/install", "/slack/oauth/callback"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post("/slack/commands", content=b"x").status_code, 404)

    def test_bad_key_is_refused_without_saving(self):
        csrf = self.sign_in()
        res = self.client.post("/app/kalshi", data={"csrf": csrf, "key_id": "k", "private_key": "not a key"})
        self.assertIn("not a valid", res.text)
        self.assertIsNone(self.db.kalshi_credentials(Database.LOCAL_TENANT))

    def test_live_mode_needs_a_verified_key_and_the_typed_confirmation(self):
        csrf = self.sign_in()
        t = Database.LOCAL_TENANT
        bot_id = self.db.create_bot(t, "b", "S", PriceBandRule().model_dump(), "x")
        self.client.post(f"/app/bots/{bot_id}/mode", data={"csrf": csrf, "mode": "live", "confirm": "yes"})
        self.assertEqual(self.db.bot(t, bot_id)["mode"], "paper")
        self.client.post(f"/app/bots/{bot_id}/mode", data={"csrf": csrf, "mode": "live", "confirm": "REAL MONEY"})
        self.assertEqual(self.db.bot(t, bot_id)["mode"], "paper")              # no verified key yet
        box = self.app.state.box
        self.db.save_kalshi_credentials(t, box.seal("K"), box.seal("P"), "••K", "x")
        res = self.client.post(f"/app/bots/{bot_id}/mode", data={"csrf": csrf, "mode": "live", "confirm": "REAL MONEY"})
        self.assertEqual(self.db.bot(t, bot_id)["mode"], "live")
        self.assertIn("switched off in this installation", res.text)             # TICKWISE_LIVE_TRADING_ENABLED=false

    def test_live_bot_waits_for_the_owner_switch_then_can_run(self):
        t = Database.LOCAL_TENANT
        box = self.app.state.box
        _, pem = rsa_pem()
        self.db.save_kalshi_credentials(t, box.seal("KEY"), box.seal(pem), "••KEY", "x")
        bot_id = self.db.create_bot(t, "b", "KXTEST", PriceBandRule().model_dump(), "x")
        self.db.set_bot_mode(t, bot_id, "live", "x")
        self.db.set_bot_enabled(t, bot_id, True, "x")
        sup = Supervisor(EngineContext(self.s, self.db, box, FakeMarketData(), None, Alerter(self.db, box, post=lambda *a: True)))
        sup.step()
        self.assertEqual(sup.runners, {})
        self.assertIn("switched off", self.db.bot(t, bot_id)["status_text"])
        live = settings(live=True)
        ctx = EngineContext(live, self.db, box, FakeMarketData(), None, None)
        broker, reason = ctx.broker_for(self.db.tenant(t), self.db.bot(t, bot_id))
        self.assertIsNone(reason)
        self.assertEqual(broker.mode, "live")

    def test_alert_webhook_is_tested_before_it_is_saved(self):
        csrf = self.sign_in()
        t = Database.LOCAL_TENANT
        res = self.client.post("/app/alerts", data={"csrf": csrf, "webhook_url": "https://example.com/hook"})
        self.assertIn("not a Slack incoming-webhook URL", res.text)
        self.assertEqual(self.http.posts, [])
        self.http.answer = "invalid_token"
        res = self.client.post("/app/alerts", data={"csrf": csrf, "webhook_url": HOOK})
        self.assertIn("did not accept", res.text)
        self.assertIsNone(self.db.slack_install(t))
        self.http.answer = "ok"
        res = self.client.post("/app/alerts", data={"csrf": csrf, "webhook_url": HOOK})
        self.assertIn("connected", res.text)
        stored = self.db.slack_install(t)
        self.assertNotIn(HOOK, str(stored))                                    # sealed, not plain
        self.assertEqual(self.app.state.box.open(stored["webhook_url_sealed"]), HOOK)
        sent = []
        self.assertTrue(Alerter(self.db, self.app.state.box, post=lambda url, p: sent.append(url) or True).send(t, {"x": 1}))
        self.assertEqual(sent, [HOOK])
        self.assertIn("your Slack webhook", self.client.get("/app").text)

    def test_every_page_renders(self):
        self.sign_in()
        t = Database.LOCAL_TENANT
        bot_id = self.db.create_bot(t, "fav", "KXETH15M", PriceBandRule().model_dump(), "x")
        for path in ("/app", "/app/kalshi", "/app/alerts", "/app/bots/new", f"/app/bots/{bot_id}", "/app/activity"):
            self.assertEqual(self.client.get(path).status_code, 200, path)


if __name__ == "__main__":
    unittest.main()
