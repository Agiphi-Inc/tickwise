"""One engine process per workspace, fed by a shared market-data feed."""
import unittest

from helpers import FakeMarketData, needs_hosted, settings
from tickwise.alerts import Alerter
from tickwise.brokers import PaperBroker
from tickwise.config import config_errors
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import AT_CAPACITY, BotRunner, EngineContext, Supervisor, TenantParent, build_context
from tickwise.feed import Feed, FeedStore, SharedMarketData, UNKNOWN_FEE
from tickwise.health import snapshot
from tickwise.rules import PriceBandRule

QUOTE = {"yes_ask": 0.62, "yes_bid": 0.60, "no_ask": 0.40, "no_bid": 0.38}


def world(**extra):
    s = settings(**extra)
    db, box = Database(s.database_path), SecretBox(s.master_key)
    return s, db, box


def running_bot(db, tenant, series="KXTEST", **rule):
    bot = db.create_bot(tenant, "b", series, PriceBandRule(**rule).model_dump(), "x", paper_balance=100)
    db.set_bot_enabled(tenant, bot, True, "x")
    return bot


class Settings(unittest.TestCase):
    def test_hosted_runs_one_process_per_workspace_and_selfhost_one_process(self):
        self.assertEqual(settings().engine_isolation, "tenant")
        self.assertEqual(settings(mode="selfhost").engine_isolation, "shared")
        self.assertEqual(settings().engine_max_tenants, 24)
        self.assertEqual(settings(TICKWISE_ENGINE_MAX_TENANTS="999").engine_max_tenants, 200)

    def test_paid_plans_refuse_to_start_without_per_workspace_processes(self):
        billing = dict(TICKWISE_BILLING="test", STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x",
                       STRIPE_PRICE_PRO="price_a", STRIPE_PRICE_TEAM="price_b")
        self.assertEqual(config_errors(settings(**billing)), [])
        errors = config_errors(settings(TICKWISE_ENGINE_ISOLATION="shared", **billing))
        self.assertTrue(any("one engine process per workspace" in e for e in errors), errors)
        self.assertTrue(config_errors(settings(TICKWISE_ENGINE_ISOLATION="sideways")))


class SharedFeed(unittest.TestCase):
    def setUp(self):
        self.s, self.db, self.box = world()
        self.md = FakeMarketData()
        self.now = [self.md.now]
        self.store = FeedStore(self.s.data_dir / "feed.db")
        self.feed = Feed(self.md, self.db, self.store, clock=lambda: self.now[0])
        self.shared = SharedMarketData(self.store, clock=lambda: self.now[0])
        self.t = self.db.upsert_tenant_for_slack("T", "T")

    def test_feed_reads_only_what_is_watched(self):
        self.assertEqual(self.feed.step(), (0, 0))
        self.assertIsNone(self.shared.current_market("KXTEST"))
        running_bot(self.db, self.t)
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        self.assertEqual(self.feed.step(), (1, 0))
        self.assertEqual(self.shared.current_market("KXTEST")["ticker"], "KXTEST-1")
        self.assertEqual(self.shared.quote("KXTEST-1")["yes_ask"], 0.62)
        self.assertEqual(self.shared.fee_type("KXTEST"), "quadratic")
        self.assertTrue(self.shared.trading_active())

    def test_readers_fail_closed_when_the_feed_stalls(self):
        running_bot(self.db, self.t)
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        self.feed.step()
        self.now[0] += 6                                   # quotes are good for 5 seconds
        self.assertEqual(self.shared.quote("KXTEST-1"), {})
        self.assertTrue(self.shared.trading_active())
        self.now[0] += 120                                 # status for 90, the market for 120
        self.assertFalse(self.shared.trading_active())
        self.assertIsNone(self.shared.current_market("KXTEST"))

    def test_unknown_things_are_missing_or_conservative(self):
        self.assertEqual(self.shared.quote("NOPE"), {})
        self.assertIsNone(self.shared.result("NOPE"))
        self.assertEqual(self.shared.fee_type("NOPE"), UNKNOWN_FEE)
        self.assertFalse(self.shared.trading_active())
        self.assertIsNone(self.shared.status_ok_at)

    def test_one_failing_series_does_not_stop_the_others(self):
        running_bot(self.db, self.t, series="KXBAD")
        running_bot(self.db, self.t, series="KXTEST")
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        real = self.md.current_market
        self.md.current_market = lambda series: (_ for _ in ()).throw(RuntimeError("boom")) if series == "KXBAD" else real(series)
        self.feed.step()
        self.assertEqual(self.feed.errors, 1)
        self.assertIsNone(self.shared.current_market("KXBAD"))
        self.assertEqual(self.shared.quote("KXTEST-1")["no_ask"], 0.40)

    def test_a_bot_trades_and_settles_through_the_feed_alone(self):
        bot_id = running_bot(self.db, self.t, min_price=0.55, max_price=0.75, start_shield_seconds=0, order_type="taker")
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        ctx = EngineContext(self.s, self.db, self.box, self.shared, None, Alerter(self.db, self.box, post=lambda *a: True))
        bot = self.db.bot(self.t, bot_id)
        runner = BotRunner(ctx, self.db.tenant(self.t), bot,
                           PaperBroker(self.db, self.shared, self.t, bot, clock=lambda: self.now[0]))
        runner.step(self.now[0])                           # nothing published yet
        self.assertEqual(self.db.open_positions(self.t, bot_id), [])
        self.feed.step()
        runner.step(self.now[0])
        position = self.db.open_positions(self.t, bot_id)
        self.assertEqual([(p["market_ticker"], p["side"]) for p in position], [("KXTEST-1", "yes")])
        self.md.results["KXTEST-1"] = "yes"
        self.feed.step()                                   # the open position puts the market on the watch list
        runner.step(self.now[0])
        closed = self.db.closed_positions(self.t, bot_id)
        self.assertEqual(len(closed), 1)
        self.assertGreater(closed[0]["pnl_dollars"], 0)

    def test_a_workspace_process_never_builds_a_kalshi_client(self):
        ctx = build_context(self.s, feed_reader=True)
        self.assertIsInstance(ctx.md, SharedMarketData)
        self.assertFalse(hasattr(ctx.md, "public"))


class FakeProc:
    def __init__(self):
        self.alive, self.exitcode, self.terminated = True, None, False

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated, self.alive = True, False


class Processes(unittest.TestCase):
    def setUp(self):
        self.s, self.db, _ = world(TICKWISE_ENGINE_MAX_TENANTS="2")
        self.now = [1000.0]
        self.workers, self.feeds = [], []

        def start_worker(tenant_id, name):
            proc = FakeProc()
            self.workers.append((tenant_id, name, proc))
            return proc

        def start_feed():
            self.feeds.append(FakeProc())
            return self.feeds[-1]

        self.parent = TenantParent(self.s, start_worker=start_worker, start_feed=start_feed, clock=lambda: self.now[0])
        self.tenants = [self.db.upsert_tenant_for_slack(f"T{i}", f"T{i}") for i in range(3)]

    def test_a_supervisor_bound_to_one_workspace_runs_only_its_bots(self):
        bots = {t: running_bot(self.db, t) for t in self.tenants}
        s, db, box = self.s, self.db, SecretBox(self.s.master_key)
        ctx = EngineContext(s, db, box, FakeMarketData(), None, Alerter(db, box, post=lambda *a: True))
        sup = Supervisor(ctx, name="w0", only=self.tenants[1])
        sup.reconcile()
        self.assertEqual(set(sup.runners), {bots[self.tenants[1]]})

    def test_one_process_per_workspace_with_a_running_bot(self):
        self.parent.check()
        self.assertEqual((len(self.feeds), self.workers), (1, []))      # the feed always runs
        a, b = running_bot(self.db, self.tenants[0]), running_bot(self.db, self.tenants[1])
        running_bot(self.db, self.tenants[0])                           # a second bot, same workspace
        self.parent.check()
        self.assertEqual({t for t, _, _ in self.workers}, set(self.tenants[:2]))
        self.assertEqual({n for _, n, _ in self.workers}, {"w0", "w1"})
        self.parent.check()
        self.assertEqual(len(self.workers), 2)                          # nothing started twice
        self.db.set_bot_enabled(self.tenants[1], b, False, "x")
        self.parent.check()
        stopped = [p for t, _, p in self.workers if t == self.tenants[1]][0]
        self.assertTrue(stopped.terminated)
        self.assertNotIn(self.tenants[1], self.parent.slots)

    def test_a_crashed_workspace_process_restarts_alone_after_a_delay(self):
        for t in self.tenants[:2]:
            running_bot(self.db, t)
        self.parent.check()
        first = self.workers[0]
        first[2].alive, first[2].exitcode = False, -9
        self.parent.check()
        self.assertEqual(len(self.workers), 2)                          # noticed; waits 2 s
        self.now[0] += 2.1
        self.parent.check()
        self.assertEqual([(t, n) for t, n, _ in self.workers[2:]], [(first[0], first[1])])
        self.assertTrue(self.workers[1][2].alive)                       # the other workspace never stopped
        beat = {b["worker"]: b for b in self.db.heartbeats()}["parent"]
        self.assertEqual((beat["bots"], beat["restarts"]), (2, 1))

    def test_a_dead_feed_is_restarted(self):
        self.parent.check()
        self.feeds[0].alive = False
        self.parent.check()
        self.now[0] += 2.1
        self.parent.check()
        self.assertEqual(len(self.feeds), 2)

    def test_a_workspace_beyond_the_limit_waits_and_is_told_so(self):
        bots = [running_bot(self.db, t) for t in self.tenants]          # three workspaces, room for two
        self.parent.check()
        self.assertEqual(len(self.workers), 2)
        served = {t for t, _, _ in self.workers}
        waiting = [t for t in self.tenants if t not in served]
        self.assertEqual(len(waiting), 1)
        bot = self.db.bot(waiting[0], bots[self.tenants.index(waiting[0])])
        self.assertEqual(bot["status_text"], AT_CAPACITY)
        freed = next(iter(served))
        self.db.set_bot_enabled(freed, bots[self.tenants.index(freed)], False, "x")
        self.parent.check()                                             # room again: the waiting one starts
        self.assertEqual({t for t, _, p in self.workers if p.alive}, (served - {freed}) | set(waiting))


class StoppedBots(unittest.TestCase):
    """Stopping a bot must not strand the position it holds."""

    def setUp(self):
        self.s, self.db, self.box = world()
        self.md = FakeMarketData()
        self.t = self.db.upsert_tenant_for_slack("T", "T")
        self.ctx = EngineContext(self.s, self.db, self.box, self.md, None, Alerter(self.db, self.box, post=lambda *a: True))
        self.bot = running_bot(self.db, self.t, start_shield_seconds=0, order_type="taker")
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        self.sup = Supervisor(self.ctx, clock=lambda: self.md.now)
        self.sup.step()
        self.assertEqual(len(self.db.open_positions(self.t, self.bot)), 1)

    def test_a_stopped_bots_position_still_settles_and_nothing_new_is_opened(self):
        self.db.set_bot_enabled(self.t, self.bot, False, "x")
        self.sup.step()
        self.assertEqual(self.db.bot(self.t, self.bot)["status_text"], "stopped: waiting for its open position to settle")
        self.md.results["KXTEST-1"] = "yes"
        self.sup.step()
        self.assertEqual(self.db.open_positions(self.t, self.bot), [])
        self.assertEqual(len(self.db.closed_positions(self.t, self.bot)), 1)
        self.md.market = {"ticker": "KXTEST-2", "open_ts": self.md.now - 200, "close_ts": self.md.now + 700, "title": "next"}
        self.md.quotes["KXTEST-2"] = dict(QUOTE)
        for _ in range(3):
            self.sup.step()
        self.assertEqual(self.db.open_positions(self.t, self.bot), [])     # stopped means no new entries
        self.assertEqual(self.sup.runners, {})
        self.assertEqual(self.db.bot(self.t, self.bot)["status_text"], "stopped")

    def test_a_stopped_bot_still_applies_its_stop_loss(self):
        self.db.update_bot_rule(self.t, self.bot, "b", "KXTEST",
                                PriceBandRule(start_shield_seconds=0, order_type="taker", stop_loss=0.10).model_dump(), "x")
        self.db.set_bot_enabled(self.t, self.bot, False, "x")
        self.md.quotes["KXTEST-1"] = {"yes_ask": 0.42, "yes_bid": 0.40, "no_ask": 0.60, "no_bid": 0.58}
        self.sup.step()
        closed = self.db.closed_positions(self.t, self.bot)
        self.assertEqual([p["exit_reason"] for p in closed], ["stop loss"])

    def test_feed_and_parent_keep_serving_a_stopped_bot_with_a_position(self):
        self.db.set_bot_enabled(self.t, self.bot, False, "x")
        self.assertEqual(self.db.watched_markets(), ({"KXTEST"}, {"KXTEST-1"}))
        started = []
        parent = TenantParent(self.s, start_worker=lambda t, n: started.append(t) or FakeProc(), start_feed=FakeProc)
        parent.check()
        self.assertEqual(started, [self.t])
        self.md.results["KXTEST-1"] = "yes"
        self.sup.step()
        parent.check()
        self.assertEqual(parent.slots, {})                                 # settled: the process is released


@needs_hosted
class Health(unittest.TestCase):
    def setUp(self):
        import time
        self.time = time
        self.s, self.db, _ = world()

    def beat(self, worker, age=0.0, **fields):
        now = self.time.time()
        self.db.heartbeat(worker, **fields)
        with self.db.connect() as conn:
            conn.execute("UPDATE engine_heartbeats SET at = ? WHERE worker = ?", (now - age, worker))

    def test_parent_and_feed_with_no_bots_is_operational(self):
        self.assertEqual(snapshot(self.s, self.db)["status"], "down")
        now = self.time.time()
        self.beat("parent", bots=0)
        self.beat("feed", kalshi_ok_at=now, kalshi_trading=1)
        snap = snapshot(self.s, self.db)
        self.assertEqual((snap["status"], snap["components"]["kalshi_market_data"]), ("ok", "ok"))
        self.assertTrue(snap["components"]["engine"]["per_workspace"])

    def test_a_missing_workspace_process_or_feed_shows(self):
        now = self.time.time()
        self.beat("parent", bots=2)
        self.beat("feed", kalshi_ok_at=now, kalshi_trading=1)
        self.beat("w0")
        snap = snapshot(self.s, self.db)["components"]["engine"]
        self.assertEqual((snap["status"], snap["workers_running"], snap["workers_expected"]), ("degraded", 1, 2))
        self.beat("w1")
        self.assertEqual(snapshot(self.s, self.db)["status"], "ok")
        self.beat("feed", age=120, kalshi_ok_at=now, kalshi_trading=1)
        self.assertEqual(snapshot(self.s, self.db)["status"], "down")


if __name__ == "__main__":
    unittest.main()
