"""Paper trading end to end, the live gate, and the web app's access rules."""
import hashlib
import hmac
import re
import time
import unittest
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from helpers import FakeMarketData, quote, rsa_pem, settings, needs_hosted
from tickwise.alerts import Alerter
from tickwise.brokers import PaperBroker
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import BotRunner, EngineContext, Supervisor
from tickwise.rules import PriceBandRule


class Paper(unittest.TestCase):
    def setUp(self):
        self.s = settings()
        self.db = Database(self.s.database_path)
        self.box = SecretBox(self.s.master_key)
        self.t = self.db.upsert_tenant_for_slack("T", "T")
        self.md = FakeMarketData()
        self.sent = []
        self.alerter = Alerter(self.db, self.box, post=lambda url, payload: self.sent.append(payload) or True)
        self.db.save_slack_install(self.t, None, self.box.seal("https://hooks.slack.test/x"), "#bots", "U1")
        self.ctx = EngineContext(self.s, self.db, self.box, self.md, None, self.alerter)

    def runner(self, rule):
        bot_id = self.db.create_bot(self.t, "fav", "KXTEST", rule.model_dump(), "x", paper_balance=100)
        bot = self.db.bot(self.t, bot_id)
        return BotRunner(self.ctx, self.db.tenant(self.t), bot, PaperBroker(self.db, self.md, self.t, bot, clock=lambda: self.md.now)), bot_id

    def test_hold_then_resting_fill_then_settlement(self):
        r, bot_id = self.runner(PriceBandRule(min_price=0.95, max_price=0.99, hold_seconds=30, start_shield_seconds=60))
        self.md.quotes["KXTEST-1"] = quote(0.957, 0.96)
        for _ in range(16):                                   # 30 s in the band, seen every 2 s
            r.step(self.md.now)
            self.md.now += 2
        self.assertIsNotNone(r.pending)
        self.assertEqual(r.pending.price, 0.95)               # whole cent at or below the bid
        self.md.quotes["KXTEST-1"] = quote(0.94, 0.95)        # traded through the bid
        r.step(self.md.now)
        self.assertIsNone(r.pending)
        positions = self.db.open_positions(self.t, bot_id)
        self.assertEqual((positions[0]["side"], positions[0]["entry_price"], positions[0]["entry_fees"]), ("yes", 0.95, 0.0))
        self.assertAlmostEqual(self.db.bot(self.t, bot_id)["paper_balance_dollars"], 99.05)
        r.step(self.md.now)                                   # already entered: no second order
        self.assertEqual(len(self.db.orders(self.t, bot_id)), 1)
        self.md.results["KXTEST-1"] = "yes"
        r.step(self.md.now)
        closed = self.db.closed_positions(self.t, bot_id)
        self.assertAlmostEqual(closed[0]["pnl_dollars"], 0.05)
        self.assertAlmostEqual(self.db.bot(self.t, bot_id)["paper_balance_dollars"], 100.05)
        titles = [p["attachments"][0]["blocks"][0]["text"]["text"] for p in self.sent]
        self.assertTrue(any("ENTRY FILLED" in t and "PAPER" in t for t in titles))
        self.assertTrue(any("SETTLED — WON" in t for t in titles))

    def test_unfilled_bid_expires_and_a_losing_settlement(self):
        r, bot_id = self.runner(PriceBandRule(min_price=0.95, max_price=0.99, rest_seconds=10, start_shield_seconds=0))
        self.md.quotes["KXTEST-1"] = quote(0.957, 0.96)
        r.step(self.md.now)
        self.md.now += 11
        r.step(self.md.now)                                   # expired, then a new bid
        self.assertEqual([o["status"] for o in self.db.orders(self.t, bot_id)][::-1][:1], ["canceled"])
        self.md.quotes["KXTEST-1"] = quote(0.93, 0.94)
        r.step(self.md.now)
        self.md.results["KXTEST-1"] = "no"
        r.step(self.md.now)
        closed = self.db.closed_positions(self.t, bot_id)
        self.assertAlmostEqual(closed[0]["pnl_dollars"], -0.95)

    def test_taker_entry_and_stop_loss_exit(self):
        r, bot_id = self.runner(PriceBandRule(min_price=0.6, max_price=0.8, order_type="taker", stop_loss=0.2, start_shield_seconds=0))
        self.md.quotes["KXTEST-1"] = quote(0.69, 0.70)
        r.step(self.md.now)
        pos = self.db.open_positions(self.t, bot_id)[0]
        self.assertEqual((pos["entry_price"], pos["entry_fees"]), (0.70, 0.02))
        self.md.quotes["KXTEST-1"] = quote(0.45, 0.46)
        r.step(self.md.now)
        closed = self.db.closed_positions(self.t, bot_id)[0]
        self.assertEqual(closed["exit_reason"], "stop loss")
        self.assertAlmostEqual(closed["pnl_dollars"], 0.45 - 0.02 - 0.70 - 0.02)

    def test_no_entries_while_kalshi_trading_is_paused(self):
        r, bot_id = self.runner(PriceBandRule(min_price=0.95, max_price=0.99, start_shield_seconds=0))
        self.md.active = False
        self.md.quotes["KXTEST-1"] = quote(0.957, 0.96)
        r.step(self.md.now)
        self.assertIsNone(r.pending)
        self.assertIn("paused", self.db.bot(self.t, bot_id)["status_text"])
        self.md.active = True
        r.step(self.md.now)
        self.assertIsNotNone(r.pending)

    def test_emergency_stop_blocks_entries(self):
        r, bot_id = self.runner(PriceBandRule(min_price=0.95, max_price=0.99, start_shield_seconds=0))
        self.db.set_emergency_stop(self.t, True, "x")
        self.md.quotes["KXTEST-1"] = quote(0.957, 0.96)
        r.step(self.md.now)
        self.assertIsNone(r.pending)
        self.assertIn("emergency stop", self.db.bot(self.t, bot_id)["status_text"])


class LiveGate(unittest.TestCase):
    def test_a_live_bot_never_starts_while_the_platform_switch_is_off(self):
        s = settings(live=False)
        db, box = Database(s.database_path), SecretBox(s.master_key)
        t = db.upsert_tenant_for_slack("T", "T")
        _, pem = rsa_pem()
        db.save_kalshi_credentials(t, box.seal("KEY"), box.seal(pem), "••KEY", "x")
        bot_id = db.create_bot(t, "b", "KXTEST", PriceBandRule().model_dump(), "x")
        db.set_bot_mode(t, bot_id, "live", "x")
        db.set_bot_enabled(t, bot_id, True, "x")
        sup = Supervisor(EngineContext(s, db, box, FakeMarketData(), None, Alerter(db, box, post=lambda *a: True)))
        sup.step()
        self.assertEqual(sup.runners, {})
        self.assertIn("only available in a self-hosted Tickwise", db.bot(t, bot_id)["status_text"])


def slack_post(client, s, body: dict):
    raw = urlencode(body).encode()
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(s.slack_signing_secret.encode(), b"v0:" + ts.encode() + b":" + raw, hashlib.sha256).hexdigest()
    return client.post("/slack/commands", content=raw, headers={
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig, "Content-Type": "application/x-www-form-urlencoded"})


class Web(unittest.TestCase):
    def setUp(self):
        from tickwise.web import create_app
        self.s = settings()
        self.app = create_app(self.s)
        self.db = self.app.state.db
        self.a = self.db.upsert_tenant_for_slack("TA", "Team A")
        self.b = self.db.upsert_tenant_for_slack("TB", "Team B")
        self.client = TestClient(self.app, base_url="https://tickwise.test")

    def sign_in(self, team="TA", user="U1"):
        res = slack_post(self.client, self.s, {"team_id": team, "user_id": user, "text": "dashboard"})
        link = re.search(r"(/login\?token=\S+)", res.json()["text"]).group(1)
        self.assertEqual(self.client.get(link, follow_redirects=False).status_code, 303)
        page = self.client.get("/app")
        return re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1), link

    @needs_hosted

    def test_slack_commands_require_a_valid_signature(self):
        res = self.client.post("/slack/commands", content=b"team_id=TA&text=stop", headers={
            "X-Slack-Request-Timestamp": str(int(time.time())), "X-Slack-Signature": "v0=bad"})
        self.assertEqual(res.status_code, 401)
        self.assertFalse(self.db.tenant(self.a)["emergency_stop"])
        slack_post(self.client, self.s, {"team_id": "TA", "user_id": "U1", "text": "stop"})
        self.assertTrue(self.db.tenant(self.a)["emergency_stop"])
        self.assertFalse(self.db.tenant(self.b)["emergency_stop"])

    @needs_hosted

    def test_dashboard_needs_a_session_and_links_work_once(self):
        self.assertIn(self.client.get("/app", follow_redirects=False).status_code, (303, 307))
        _, link = self.sign_in()
        self.assertIn("Team A", self.client.get("/app").text)
        other = TestClient(self.app, base_url="https://tickwise.test")
        other.get(link, follow_redirects=False)
        self.assertIn(other.get("/app", follow_redirects=False).status_code, (303, 307))

    @needs_hosted

    def test_forms_need_csrf_and_tenants_cannot_reach_each_other(self):
        csrf, _ = self.sign_in()
        form = {"name": "fav", "series_ticker": "kxeth15m", "min_price": "0.95", "max_price": "0.99"}
        self.assertEqual(self.client.post("/app/bots/new", data=form, follow_redirects=False).status_code, 403)
        res = self.client.post("/app/bots/new", data={**form, "csrf": csrf}, follow_redirects=False)
        self.assertEqual(res.status_code, 303)
        bot_id = res.headers["location"].split("/app/bots/")[1].split("?")[0]
        bot = self.db.bot(self.a, bot_id)
        self.assertEqual((bot["series_ticker"], bot["mode"], bot["rule"]["min_price"]), ("KXETH15M", "paper", 0.95))
        foreign = self.db.create_bot(self.b, "theirs", "KXBTC15M", PriceBandRule().model_dump(), "x")
        self.assertEqual(self.client.get(f"/app/bots/{foreign}").status_code, 404)
        self.assertEqual(self.client.post(f"/app/bots/{foreign}/enable", data={"csrf": csrf, "on": "1"}).status_code, 404)
        self.assertFalse(self.db.bot(self.b, foreign)["enabled"])

    @needs_hosted

    def test_bad_rule_and_bad_key_are_refused_without_saving(self):
        csrf, _ = self.sign_in()
        res = self.client.post("/app/bots/new", data={"csrf": csrf, "name": "x", "series_ticker": "S", "min_price": "0.9", "max_price": "0.5"})
        self.assertIn("Rule not saved", res.text)
        self.assertEqual(self.db.bots(self.a), [])

    @needs_hosted

    def test_hosted_never_accepts_a_kalshi_key_or_live_mode(self):
        csrf, _ = self.sign_in()
        self.assertEqual(self.client.post("/app/kalshi", data={"csrf": csrf, "key_id": "k", "private_key": "x"}).status_code, 404)
        self.assertIn("self-host only", self.client.get("/app/kalshi").text)
        self.assertIsNone(self.db.kalshi_credentials(self.a))
        bot_id = self.db.create_bot(self.a, "b", "S", PriceBandRule().model_dump(), "x")
        res = self.client.post(f"/app/bots/{bot_id}/mode", data={"csrf": csrf, "mode": "live", "confirm": "REAL MONEY"})
        self.assertIn("self-hosted", res.text)
        self.assertEqual(self.db.bot(self.a, bot_id)["mode"], "paper")

    @needs_hosted

    def test_shadow_copies_the_rule_in_paper(self):
        csrf, _ = self.sign_in()
        bot_id = self.db.create_bot(self.a, "b", "S", PriceBandRule(min_price=0.9, max_price=0.99).model_dump(), "x")
        res = self.client.post(f"/app/bots/{bot_id}/shadow", data={"csrf": csrf}, follow_redirects=False)
        shadow = self.db.bot(self.a, res.headers["location"].split("/app/bots/")[1].split("?")[0])
        self.assertEqual((shadow["shadow_of"], shadow["mode"], shadow["enabled"], shadow["rule"]["min_price"]), (bot_id, "paper", True, 0.9))

    @needs_hosted

    def test_security_headers_and_no_api_docs(self):
        res = self.client.get("/")
        self.assertEqual(res.headers["X-Frame-Options"], "DENY")
        self.assertIn("Strict-Transport-Security", res.headers)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        self.assertEqual(self.client.get("/redoc").status_code, 404)
        self.assertNotIn("swagger", self.client.get("/docs").text.lower())


if __name__ == "__main__":
    unittest.main()


class PagesRender(unittest.TestCase):
    @needs_hosted
    def test_every_dashboard_page_renders(self):
        from tickwise.web import create_app
        s = settings()
        app = create_app(s)
        db = app.state.db
        t = db.upsert_tenant_for_slack("TA", "Team A")
        bot_id = db.create_bot(t, "fav", "KXETH15M", PriceBandRule().model_dump(), "x")
        p = db.open_position(t, bot_id, "paper", "KXETH15M-1", "yes", 1, 0.95)
        db.close_position(t, p, 1.0, "settled yes", 0.05)
        db.open_position(t, bot_id, "paper", "KXETH15M-2", "no", 1, 0.96)
        db.record_order(t, bot_id, "paper", "o1", "KXETH15M-2", "no", "buy", 0.96, 1, "filled")
        client = TestClient(app, base_url="https://tickwise.test")
        res = slack_post(client, s, {"team_id": "TA", "user_id": "U1", "text": "dashboard"})
        client.get(re.search(r"(/login\?token=\S+)", res.json()["text"]).group(1))
        for path in ("/app", "/app/kalshi", "/app/bots/new", f"/app/bots/{bot_id}", "/app/activity"):
            page = client.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertIn("Paper trading only", page.text)
        self.assertIn("+0.05", client.get(f"/app/bots/{bot_id}").text)
        status = slack_post(client, s, {"team_id": "TA", "user_id": "U1", "text": "status"}).json()["text"]
        self.assertIn("fav", status)
        self.assertEqual(client.get("/").status_code, 200)
