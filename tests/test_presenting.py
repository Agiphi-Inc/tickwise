"""Results, profit line, plain activity text, starter rules and comparisons on the dashboard."""
import re
import unittest

from fastapi.testclient import TestClient

from helpers import FakeMarketData, needs_hosted, settings
from tickwise import presenting as pr
from tickwise.alerts import Alerter
from tickwise.brokers import PaperBroker
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import BotRunner, EngineContext
from tickwise.rules import PriceBandRule, watched


def closed(*pnls, market="M"):
    return [{"pnl_dollars": p, "closed_at": i + 1, "market_ticker": f"{market}-{i}"} for i, p in enumerate(pnls)]


class Numbers(unittest.TestCase):
    def test_stats_count_wins_and_totals(self):
        s = pr.stats(closed(0.05, 0.04, -0.95, 0.06))
        self.assertEqual((s["trades"], s["wins"], s["losses"]), (4, 3, 1))
        self.assertAlmostEqual(s["pnl"], -0.80)
        self.assertAlmostEqual(s["win_rate"], 75.0)
        self.assertAlmostEqual(s["worst"], -0.95)

    def test_stats_of_nothing_have_no_rates(self):
        s = pr.stats([])
        self.assertEqual((s["trades"], s["pnl"], s["win_rate"], s["average"]), (0, 0, None, None))

    def test_profit_line_needs_two_trades_and_stays_inside_the_box(self):
        self.assertIsNone(pr.profit_line(closed(0.05)))
        line = pr.profit_line(list(reversed(closed(0.05, -0.95, 0.06))), width=100, height=50, pad=5)
        points = [tuple(map(float, p.split(","))) for p in line["points"].split()]
        self.assertEqual(len(points), 4)                       # the start at zero plus three trades
        self.assertEqual((points[0][0], points[-1][0]), (5.0, 95.0))
        self.assertTrue(all(5 <= y <= 45 for _, y in points))
        self.assertEqual(points[1][1], 5.0)                    # the high point, after the first win
        self.assertAlmostEqual(line["final"], -0.84)
        self.assertAlmostEqual(line["low"], -0.90)

    def test_compare_lines_up_markets(self):
        both = pr.compare(closed(0.05, -0.95), closed(0.04))
        self.assertEqual(both["both"], 1)
        self.assertEqual({r["market"]: (r["first"], r["second"]) for r in both["rows"]},
                         {"M-0": (0.05, 0.04), "M-1": (-0.95, None)})
        self.assertEqual((both["first"]["trades"], both["second"]["trades"]), (2, 1))


class Words(unittest.TestCase):
    def test_activity_reads_as_a_sentence_with_the_bot_name(self):
        row = pr.describe({"at": 1, "actor": "email:a@b.co", "action": "bot_started", "detail": "b_1"}, {"b_1": "My bot"})
        self.assertEqual((row["who"], row["text"]), ("a@b.co", "started My bot"))
        gone = pr.describe({"actor": "slack:U1", "action": "bot_created", "detail": "b_9 KXETH15M"}, {})
        self.assertEqual((gone["who"], gone["text"]), ("Slack user U1", "created the bot a bot that was later deleted"))
        self.assertEqual(pr.describe({"actor": "owner", "action": "account_daily_loss", "detail": "25.00"}, {})["text"],
                         "set the account daily loss limit to $25.00")

    def test_unknown_actions_fall_back_to_the_stored_code(self):
        self.assertEqual(pr.describe({"actor": "", "action": "new_thing", "detail": "x"}, {})["text"], "new_thing x")

    def test_every_starter_is_a_valid_rule_and_every_field_has_a_hint(self):
        for st in pr.STARTERS:
            rule = PriceBandRule(**pr.starter_rule(st["key"]))
            self.assertLessEqual(rule.min_price, rule.max_price, st["key"])
            self.assertLess(rule.max_price, 0.95, "starters stay clear of Agiphi's own strategy band")
        self.assertEqual(pr.starter_rule("nope"), PriceBandRule().model_dump())
        fields = set(PriceBandRule.model_fields) - {"rule_type"}
        self.assertEqual(fields, set(pr.HINTS))


class Status(unittest.TestCase):
    def test_watched_side_and_price(self):
        quote = {"yes_ask": 0.69, "no_ask": 0.33}
        self.assertEqual(watched(PriceBandRule(side="favourite"), quote), ("yes", 0.69))
        self.assertEqual(watched(PriceBandRule(side="underdog"), quote), ("no", 0.33))
        self.assertEqual(watched(PriceBandRule(side="no"), quote), ("no", 0.33))
        self.assertIsNone(watched(PriceBandRule(), {"yes_ask": 0.5, "no_ask": 0.5}))
        self.assertIsNone(watched(PriceBandRule(), {}))

    def test_waiting_status_names_the_price_and_the_band(self):
        s = settings()
        db, box, md = Database(s.database_path), SecretBox(s.master_key), FakeMarketData()
        t = db.upsert_tenant_for_slack("T", "T")
        ctx = EngineContext(s, db, box, md, None, Alerter(db, box, post=lambda url, payload: True))
        bot_id = db.create_bot(t, "fav", "KXTEST", PriceBandRule(min_price=0.90, max_price=0.97).model_dump(), "x")
        bot = db.bot(t, bot_id)
        runner = BotRunner(ctx, db.tenant(t), bot, PaperBroker(db, md, t, bot, clock=lambda: md.now))
        md.quotes["KXTEST-1"] = {"yes_ask": 0.69, "yes_bid": 0.67, "no_ask": 0.33, "no_bid": 0.31}
        runner.step(md.now)
        self.assertEqual(db.bot(t, bot_id)["status_text"], "waiting: YES ask is $0.69, outside the band $0.90 to $0.97")
        md.quotes["KXTEST-1"] = {"yes_ask": 0.71, "yes_bid": 0.69, "no_ask": 0.31, "no_bid": 0.29}
        runner.step(md.now + 1)                                # a moving price is not written every tick
        self.assertIn("$0.69", db.bot(t, bot_id)["status_text"])


@needs_hosted
class Pages(unittest.TestCase):
    def setUp(self):
        from tickwise.web import create_app
        self.s = settings()
        self.app = create_app(self.s)
        self.db = self.app.state.db
        self.t = self.db.tenant_for_email("a@b.co")
        self.client = TestClient(self.app, base_url="https://tickwise.test")
        self.client.cookies.set("tw_session", self.app.state.signer.session_cookie(self.t, "email:a@b.co"))

    def test_empty_overview_explains_the_first_steps_and_hides_real_money(self):
        text = self.client.get("/app").text
        for item in ["Your bots", "Create your first bot", "1. Pick a starting rule"]:
            self.assertIn(item, text)
        self.assertNotIn("Real money:", text)
        self.assertNotIn("Account-wide daily loss limit", text)

    def test_new_bot_offers_starters_and_prefills_the_chosen_one(self):
        text = self.client.get("/app/bots/new").text
        for st in pr.STARTERS:
            self.assertIn(f"/app/bots/new?starter={st['key']}", text)
        self.assertIn(pr.HINTS["hold_seconds"], text)
        chosen = self.client.get("/app/bots/new?starter=underdog").text
        self.assertIn('name="take_profit" value="0.15"', chosen)
        self.assertIn('value="Underdog with a take-profit"', chosen)
        self.assertIn('name="series_ticker" placeholder="KXETH15M" required value="KXETH15M"', chosen)

    def test_bot_page_leads_with_results_and_compares_with_its_shadow(self):
        rule = PriceBandRule().model_dump()
        bot = self.db.create_bot(self.t, "Main", "KXETH15M", rule, "x")
        shadow = self.db.create_bot(self.t, "Main (shadow)", "KXETH15M", rule, "x", shadow_of=bot)
        for who, pnls in ((bot, (0.05, 0.04, -0.95)), (shadow, (0.05,))):
            for i, pnl in enumerate(pnls):
                p = self.db.open_position(self.t, who, "paper", f"KXETH15M-{i}", "yes", 1, 0.95)
                self.db.close_position(self.t, p, 1.0, "settled", pnl)
        text = self.client.get(f"/app/bots/{bot}").text
        for item in ["Closed trades", "Won (2 of 3)", "67%", "<polyline", "compared with", "Market by market (1 traded by both)",
                     "Rule and settings", "Yes, delete Main"]:
            self.assertIn(item, text)
        self.assertLess(text.index("<h2>Results</h2>"), text.index("Rule and settings"))
        self.assertIn("This shadow compared with", self.client.get(f"/app/bots/{shadow}").text)

    def test_activity_is_plain_language(self):
        bot = self.db.create_bot(self.t, "Main", "KXETH15M", PriceBandRule().model_dump(), "email:a@b.co")
        self.db.set_bot_enabled(self.t, bot, True, "email:a@b.co")
        text = self.client.get("/app/activity").text
        self.assertIn("started Main", text)
        self.assertIn("created the bot Main", text)
        self.assertNotIn("bot_started", text)
        self.assertNotIn(bot, text)

    def test_top_bar_links_to_bots_activity_and_docs(self):
        text = self.client.get("/app").text
        for link in ['href="/app" class="here"', 'href="/app/activity"', 'href="/docs"']:
            self.assertIn(link, text)


if __name__ == "__main__":
    unittest.main()


class Changeover(unittest.TestCase):
    """What a bot says between markets and in a market's last seconds."""

    def runner(self, **rule):
        s = settings()
        db, box, md = Database(s.database_path), SecretBox(s.master_key), FakeMarketData()
        t = db.upsert_tenant_for_slack("T", "T")
        ctx = EngineContext(s, db, box, md, None, Alerter(db, box, post=lambda url, payload: True))
        bot_id = db.create_bot(t, "fav", "KXTEST", PriceBandRule(**rule).model_dump(), "x")
        bot = db.bot(t, bot_id)
        return BotRunner(ctx, db.tenant(t), bot, PaperBroker(db, md, t, bot, clock=lambda: md.now)), db, md, t, bot_id

    def test_between_markets(self):
        runner, db, md, t, bot_id = self.runner()
        md.market = None
        runner.step(md.now)
        self.assertEqual(db.bot(t, bot_id)["status_text"],
                         "waiting for the next market to open (none is open in this series right now)")

    def test_one_sided_book_near_the_close_and_earlier(self):
        runner, db, md, t, bot_id = self.runner()
        md.quotes["KXTEST-1"] = {"yes_ask": 0.01, "yes_bid": None, "no_ask": None, "no_bid": 0.99}
        md.market["close_ts"] = md.now + 20
        runner.step(md.now)
        self.assertEqual(db.bot(t, bot_id)["status_text"], "waiting: this market is closing; the next one opens shortly")
        md.market["close_ts"] = md.now + 800
        runner.step(md.now)
        self.assertEqual(db.bot(t, bot_id)["status_text"], "waiting for a two-sided price in this market")
