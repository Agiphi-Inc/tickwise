"""Engine isolation: tenants split across workers, crashed workers restarted, heartbeats."""
import collections
import unittest

from helpers import FakeMarketData, needs_hosted, settings
from tickwise.alerts import Alerter
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import EngineContext, Parent, Supervisor, build_context, shard_of
from tickwise.rules import PriceBandRule


class Sharding(unittest.TestCase):
    def test_every_tenant_has_exactly_one_stable_worker(self):
        ids = [f"t_{i:04x}" for i in range(400)]
        counts = collections.Counter(shard_of(t, 3) for t in ids)
        self.assertEqual(set(counts), {0, 1, 2})
        self.assertTrue(all(c > 80 for c in counts.values()), counts)   # roughly even
        self.assertEqual([shard_of(t, 3) for t in ids], [shard_of(t, 3) for t in ids])
        self.assertEqual({shard_of(t, 1) for t in ids}, {0})

    def test_a_worker_only_runs_its_own_tenants(self):
        s = settings()
        db = Database(s.database_path)
        box = SecretBox(s.master_key)
        md = FakeMarketData()
        ctx = EngineContext(s, db, box, md, None, Alerter(db, box, post=lambda *a: True))
        tenants = [db.upsert_tenant_for_slack(f"T{i}", f"T{i}") for i in range(12)]
        for t in tenants:
            bot = db.create_bot(t, "b", "KXTEST", PriceBandRule().model_dump(), "x")
            db.set_bot_enabled(t, bot, True, "x")
        seen = set()
        for index in range(2):
            sup = Supervisor(ctx, shard=(index, 2), name=f"w{index}")
            sup.reconcile()
            mine = {r.tenant["id"] for r in sup.runners.values()}
            self.assertTrue(all(shard_of(t, 2) == index for t in mine))
            self.assertFalse(mine & seen)
            seen |= mine
        self.assertEqual(seen, set(tenants))


class Heartbeats(unittest.TestCase):
    def test_worker_heartbeat_reports_bots_kalshi_and_slow_steps(self):
        s = settings()
        db = Database(s.database_path)
        box = SecretBox(s.master_key)
        md = FakeMarketData()
        md.status_ok_at = 123.0
        ctx = EngineContext(s, db, box, md, None, Alerter(db, box, post=lambda *a: True))
        t = db.upsert_tenant_for_slack("T", "T")
        bot = db.create_bot(t, "b", "KXTEST", PriceBandRule().model_dump(), "x")
        db.set_bot_enabled(t, bot, True, "x")
        sup = Supervisor(ctx, name="w0")
        sup.reconcile()
        runner = next(iter(sup.runners.values()))
        clock = iter([0.0, 10.0])
        import tickwise.engine as engine
        real = engine.time.monotonic
        engine.time.monotonic = lambda: next(clock, 10.0)
        try:
            runner.step = lambda now: None
            sup.step()
        finally:
            engine.time.monotonic = real
        sup.beat(force=True)
        beat = {b["worker"]: b for b in db.heartbeats()}["w0"]
        self.assertEqual((beat["bots"], beat["slow_steps"], beat["kalshi_ok_at"]), (1, 1, 123.0))

    def test_workers_share_the_public_rate_budget(self):
        ctx = build_context(settings(), workers=4)
        rate, capacity = ctx.limiter._specs["public"]
        self.assertEqual((rate, capacity), (25.0, 50.0))
        staging = build_context(settings(TICKWISE_PUBLIC_BUDGET="0.2"), workers=2)
        self.assertEqual(staging.limiter._specs["public"], (10.0, 20.0))


class FakeProc:
    def __init__(self):
        self.alive, self.exitcode = True, None

    def is_alive(self):
        return self.alive


class ParentRestarts(unittest.TestCase):
    def test_dead_workers_come_back_with_a_growing_delay(self):
        now = [1000.0]
        started = []

        def start(index, workers):
            p = FakeProc()
            started.append((index, p))
            return p

        parent = Parent(settings(), 2, start=start, clock=lambda: now[0])
        parent.check()
        self.assertEqual([i for i, _ in started], [0, 1])
        started[0][1].alive, started[0][1].exitcode = False, -9      # worker 0 crashes
        parent.check()                                                # noticed; waits 2 s
        self.assertEqual(len(started), 2)
        now[0] += 2.1
        parent.check()
        self.assertEqual([i for i, _ in started], [0, 1, 0])
        started[2][1].alive = False                                   # crashes again; waits 4 s
        parent.check()
        now[0] += 2.1
        parent.check()
        self.assertEqual(len(started), 3)
        now[0] += 2.0
        parent.check()
        self.assertEqual(len(started), 4)
        beat = {b["worker"]: b for b in parent.db.heartbeats()}["parent"]
        self.assertEqual((beat["bots"], beat["restarts"]), (2, 2))

    def test_hosted_defaults_to_two_workers_selfhost_to_one(self):
        self.assertEqual(settings().engine_workers, 2)
        self.assertEqual(settings(mode="selfhost").engine_workers, 1)
        self.assertEqual(settings(TICKWISE_ENGINE_WORKERS="4").engine_workers, 4)



@needs_hosted
class Status(unittest.TestCase):
    def setUp(self):
        import json, time as _t
        from fastapi.testclient import TestClient
        from tickwise.web import create_app
        self.json, self.time = json, _t
        self.s = settings(TICKWISE_ENGINE_ISOLATION="shared")     # the hashed-worker layout
        self.app = create_app(self.s)
        self.db = self.app.state.db
        self.client = TestClient(self.app, base_url="https://tickwise.test")

    def beat(self, worker, age=0.0, kalshi_age=1.0, trading=1):
        now = self.time.time()
        self.db.heartbeat(worker, kalshi_ok_at=now - kalshi_age, kalshi_trading=trading)
        with self.db.connect() as conn:
            conn.execute("UPDATE engine_heartbeats SET at = ? WHERE worker = ?", (now - age, worker))

    def test_no_engine_is_down_and_json_says_503(self):
        res = self.client.get("/status.json")
        self.assertEqual((res.status_code, res.json()["status"]), (503, "down"))
        self.assertIn("Service disruption", self.client.get("/status").text)

    def test_states(self):
        from tickwise.health import snapshot
        self.beat("w0"); self.beat("w1")
        self.assertEqual(snapshot(self.s, self.db)["status"], "ok")
        self.beat("w1", age=120)
        snap = snapshot(self.s, self.db)
        self.assertEqual((snap["status"], snap["components"]["engine"]["status"]), ("degraded", "degraded"))
        self.beat("w1"); self.beat("w0", trading=0); self.beat("w1", trading=0)
        snap = snapshot(self.s, self.db)
        self.assertEqual((snap["status"], snap["components"]["kalshi_market_data"]), ("ok", "paused"))
        self.beat("w0", kalshi_age=600); self.beat("w1", kalshi_age=600)
        self.assertEqual(snapshot(self.s, self.db)["components"]["kalshi_market_data"], "unreachable")

    def test_backup_file(self):
        from tickwise.health import snapshot
        self.beat("w0"); self.beat("w1")
        path = self.s.data_dir / "backup_status.json"
        path.write_text(self.json.dumps({"at": self.time.time() - 3600, "ok": True, "offsite": "yes"}))
        b = snapshot(self.s, self.db)["components"]["backups"]
        self.assertEqual((b["status"], b["off_machine"]), ("ok", True))
        path.write_text(self.json.dumps({"at": self.time.time() - 30 * 3600, "ok": True}))
        self.assertEqual(snapshot(self.s, self.db)["status"], "degraded")
        path.write_text(self.json.dumps({"at": self.time.time(), "ok": False}))
        self.assertEqual(snapshot(self.s, self.db)["components"]["backups"]["status"], "failed")

    def test_status_never_shows_tenant_data(self):
        t = self.db.upsert_tenant_for_slack("TSECRET", "Secret Team")
        self.beat("w0"); self.beat("w1")
        body = self.client.get("/status.json").text + self.client.get("/status").text
        for needle in ("Secret Team", "TSECRET", t, "pid"):
            self.assertNotIn(needle, body)



class SelfHostStatus(unittest.TestCase):
    def test_status_json_works_without_the_hosted_package_and_has_no_page(self):
        from fastapi.testclient import TestClient
        from tickwise.web import create_app
        client = TestClient(create_app(settings(mode="selfhost")), base_url="https://tickwise.test")
        res = client.get("/status.json")
        self.assertEqual((res.status_code, res.json()["status"]), (503, "down"))   # no engine running here
        self.assertEqual(client.get("/status").status_code, 404)
        self.assertEqual(client.get("/robots.txt").text, "User-agent: *\nDisallow: /\n")
        self.assertEqual(client.get("/login", follow_redirects=False).headers["location"], "/")


if __name__ == "__main__":
    unittest.main()
