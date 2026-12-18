"""The public demonstration bot on the hosted home page."""
import time
import unittest

from fastapi.testclient import TestClient

from helpers import needs_hosted, settings
from tickwise import presenting as pr
from tickwise.db import Database
from tickwise.rules import PriceBandRule


class DemoAccount(unittest.TestCase):
    def test_created_once_with_one_running_paper_bot(self):
        db = Database(settings().database_path)
        first = pr.ensure_demo(db)
        self.assertEqual(pr.ensure_demo(db), first)
        bots = db.bots(db.DEMO_TENANT)
        self.assertEqual([(b["id"], b["mode"], bool(b["enabled"]), b["series_ticker"]) for b in bots],
                         [(first, "paper", True, "KXBTC15M")])
        rule = PriceBandRule(**bots[0]["rule"])
        self.assertLess(rule.max_price, 0.95, "the demo stays clear of Agiphi's own strategy band")
        self.assertEqual(rule.contracts, 1)

    def test_snapshot_reports_only_the_demo_bot(self):
        db = Database(settings().database_path)
        bot = pr.ensure_demo(db)
        other = db.tenant_for_email("private@example.com")
        secret = db.create_bot(other, "SECRET BOT", "KXETH15M", PriceBandRule().model_dump(), "x")
        p = db.open_position(other, secret, "paper", "KXETH15M-9", "yes", 1, 0.70)
        db.close_position(other, p, 1.0, "settled", 9.99)
        now = time.time()
        self.assertEqual(pr.demo_snapshot(db, now)["stats"]["trades"], 0)
        self.assertIsNone(pr.demo_snapshot(db, now)["line"])
        for i, pnl in enumerate((0.29, -0.71, 0.33)):
            p = db.open_position(db.DEMO_TENANT, bot, "paper", f"KXBTC15M-{i}", "yes", 1, 0.70)
            db.close_position(db.DEMO_TENANT, p, 1.0, "settled", pnl)
        snap = pr.demo_snapshot(db, time.time())
        self.assertEqual((snap["stats"]["trades"], snap["stats"]["wins"]), (3, 2))
        self.assertAlmostEqual(snap["stats"]["pnl"], -0.09)
        self.assertEqual(len(snap["recent"]), 3)
        self.assertTrue(snap["line"]["points"])
        self.assertNotIn("SECRET", str(snap))
        self.assertNotIn("9.99", str(snap))

    def test_no_demo_on_a_self_hosted_copy(self):
        self.assertFalse(settings(mode="selfhost").demo_enabled)
        self.assertTrue(settings().demo_enabled)
        self.assertFalse(settings(TICKWISE_DEMO="false").demo_enabled)


@needs_hosted
class DemoOnTheSite(unittest.TestCase):
    def setUp(self):
        from tickwise.web import create_app
        self.app = create_app(settings())
        self.db = self.app.state.db
        self.client = TestClient(self.app, base_url="https://tickwise.test")

    def test_live_bot_page_shows_the_panel_and_loads_its_script_from_the_site(self):
        text = self.client.get("/demo").text
        for item in ['id="demo"', "Live demo bot", "paper money", "not a recommendation", 'src="/static/demo.js',
                     "nobody has tuned", "wins and losses alike"]:
            self.assertIn(item, text)
        self.assertNotIn("<script>", text)                                 # the content policy allows no inline script
        self.assertIn("javascript", self.client.get("/static/demo.js").headers["content-type"])

    def test_home_page_shows_a_labelled_illustration_not_results(self):
        text = self.client.get("/").text
        for item in ['class="how"', "Illustration · made-up numbers", "It is not a record of results and not a recommendation",
                     'href="/demo"', "wins and losses alike"]:
            self.assertIn(item, text)
        for item in ['id="demo"', "/static/demo.js", "Profit, USD", "<script>"]:
            self.assertNotIn(item, text)                                   # no live figures and no script on the home page
        self.assertIn("+0.30", text)                                       # the walk-through shows a win ...
        self.assertIn("−0.72", text)                                       # ... and a loss

    def test_the_illustration_is_plain_css_and_respects_reduced_motion(self):
        css = self.client.get("/static/brand.css").text
        self.assertIn("@media (prefers-reduced-motion: no-preference)", css)
        motion = css[css.index('/* The walk-through plays'):]
        self.assertIn("how-price", motion)
        self.assertNotIn("opacity: 0; }", motion[motion.index("@keyframes how-l1"):])      # log lines are never fully hidden
        self.assertNotIn("animation", css[css.index('/* "How a bot runs"'):css.index('/* The walk-through plays')])

    def test_feed_is_public_cached_and_about_the_demo_only(self):
        res = self.client.get("/demo.json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("max-age=5", res.headers["cache-control"])
        body = res.json()
        self.assertEqual((body["series"], body["running"], body["stats"]["trades"]), ("KXBTC15M", True, 0))
        self.assertNotIn("tenant", res.text)

    def test_nobody_can_sign_in_to_the_demo_account(self):
        self.assertIsNone(self.db.tenant(self.db.DEMO_TENANT)["slack_team_id"])
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_accounts WHERE tenant_id = ?",
                                          (self.db.DEMO_TENANT,)).fetchone()[0], 0)
        self.assertEqual(self.client.get("/app", follow_redirects=False).status_code, 303)

    def test_switched_off_there_is_no_live_bot_page_or_link(self):
        from tickwise.web import create_app
        off = TestClient(create_app(settings(TICKWISE_DEMO="false")), base_url="https://tickwise.test")
        text = off.get("/").text
        self.assertIn('class="how"', text)                                 # the illustration needs no bot
        self.assertNotIn('href="/demo"', text)
        self.assertEqual(off.get("/demo").status_code, 404)
        self.assertEqual(off.get("/demo.json").status_code, 404)


if __name__ == "__main__":
    unittest.main()
