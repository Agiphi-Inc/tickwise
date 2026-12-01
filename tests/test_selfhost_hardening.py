"""Self-hosted, real money: sign-in sessions, orders that must not be lost or doubled, and the
check of the engine's results against Kalshi's settlements."""
import os
import unittest

from fastapi.testclient import TestClient

from helpers import OWNER_PASSWORD, FakeMarketData, needs_hosted, owner_hash, settings
from tickwise import reconcile
from tickwise.alerts import Alerter
from tickwise.auth import PasswordGate, hash_password, password_mark
from tickwise.brokers import LiveBroker, OrderOutcomeUnknown
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import BotRunner, EngineContext
from tickwise.rules import PriceBandRule

QUOTE = {"yes_ask": 0.62, "yes_bid": 0.60, "no_ask": 0.40, "no_bid": 0.38}


class Sessions(unittest.TestCase):
    def app(self, **extra):
        from tickwise.web import create_app
        self.s = settings(mode="selfhost", **extra)
        app = create_app(self.s)
        return app, TestClient(app, base_url="https://tickwise.test")

    def test_signing_out_ends_every_session_including_a_copied_cookie(self):
        app, client = self.app()
        client.post("/login", data={"password": OWNER_PASSWORD})
        stolen = client.cookies.get("tw_session")
        page = client.get("/app")
        self.assertEqual(page.status_code, 200)
        import re
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)
        client.post("/logout", data={"csrf": csrf})
        thief = TestClient(app, base_url="https://tickwise.test")
        thief.cookies.set("tw_session", stolen)
        self.assertEqual(thief.get("/app", follow_redirects=False).status_code, 303)

    def test_changing_the_owner_password_ends_older_sessions(self):
        from tickwise.web import create_app
        app, client = self.app()
        client.post("/login", data={"password": OWNER_PASSWORD})
        cookie = client.cookies.get("tw_session")
        changed = settings(mode="selfhost", TICKWISE_DATA_DIR=str(self.s.data_dir),
                           TICKWISE_SESSION_SECRET=self.s.session_secret, TICKWISE_MASTER_KEY=self.s.master_key,
                           TICKWISE_ADMIN_PASSWORD_HASH=hash_password("a different long password"))
        other = TestClient(create_app(changed), base_url="https://tickwise.test")
        other.cookies.set("tw_session", cookie)
        self.assertEqual(other.get("/app", follow_redirects=False).status_code, 303)
        self.assertNotEqual(password_mark(owner_hash()), password_mark(changed.admin_password_hash))

    def test_guessing_is_slowed_for_everyone_however_the_address_changes(self):
        now = [1000.0]
        gate = PasswordGate(clock=lambda: now[0])
        for i in range(PasswordGate.TOTAL_TRIES):
            self.assertEqual(gate.wait_seconds(f"10.0.0.{i}"), 0)
            gate.failed(f"10.0.0.{i}")
            now[0] += 1
        self.assertGreater(gate.wait_seconds("203.0.113.77"), 0)          # an address never seen before
        now[0] += PasswordGate.WINDOW + 1
        self.assertEqual(gate.wait_seconds("203.0.113.77"), 0)

    def test_dashboard_warns_when_the_settings_file_is_readable_by_others(self):
        app, client = self.app()
        env = self.s.data_dir / ".env"
        env.write_text("TICKWISE_MODE=selfhost\n")
        os.chmod(env, 0o644)
        client.post("/login", data={"password": OWNER_PASSWORD})
        self.assertIn("can be read by other users", client.get("/app").text)
        os.chmod(env, 0o600)
        self.assertNotIn("can be read by other users", client.get("/app").text)


class FakeKalshi:
    """Enough of Kalshi for the live broker: orders, their state and their fills."""

    def __init__(self):
        self.orders, self.status, self.cash = [], {}, 500.0
        self.silent = False

    def balance_dollars(self):
        return self.cash

    def create_order(self, **kw):
        if self.silent:
            raise TimeoutError("no answer")
        self.orders.append(kw)
        oid = f"ex{len(self.orders)}"
        done = kw["time_in_force"] == "immediate_or_cancel"
        self.status[oid] = {"order_id": oid, "status": "executed" if done else "resting",
                            "fill_count_fp": str(kw["contracts"]) if done else "0"}
        return self.status[oid]

    def get_order(self, oid):
        return self.status[oid]

    def cancel_order(self, oid, ticker):
        if self.status[oid]["status"] == "resting":
            self.status[oid]["status"] = "canceled"

    def fills(self, oid, ticker):
        order = self.orders[int(oid[2:]) - 1]
        q = float(self.status[oid]["fill_count_fp"])
        yes = order["price"] if order["side"] == "yes" else 1 - order["price"]
        return [{"count_fp": str(q), "yes_price_dollars": f"{yes:.4f}", "fee_cost": "0.070000"}] if q else []


class RealMoneyOrders(unittest.TestCase):
    def setUp(self):
        self.s = settings(live=True)
        self.db = Database(self.s.database_path)
        self.t = self.db.ensure_local_tenant()
        self.bot_id = self.db.create_bot(self.t, "b", "KXTEST", PriceBandRule(start_shield_seconds=0, order_type="taker").model_dump(), "x")
        self.md, self.k = FakeMarketData(), FakeKalshi()

    def broker(self):
        return LiveBroker(self.db, self.md, self.t, self.db.bot(self.t, self.bot_id), self.k, clock=lambda: self.md.now)

    def test_fees_are_read_from_kalshis_fill_records(self):
        broker = self.broker()
        pending = broker.buy(self.md.market, "yes", 0.70, 2, True, 0)
        broker.poll(pending, {})
        position = self.db.open_positions(self.t, self.bot_id)[0]
        self.assertAlmostEqual(position["entry_fees"], 0.07)
        self.assertAlmostEqual(broker.settle(position, "yes"), (1 - 0.70) * 2 - 0.07)

    def test_no_answer_from_kalshi_is_never_followed_by_a_second_order(self):
        self.k.silent = True
        with self.assertRaises(OrderOutcomeUnknown):
            self.broker().buy(self.md.market, "yes", 0.70, 1, True, 0)
        order = self.db.orders(self.t, self.bot_id)[0]
        self.assertEqual(order["status"], "unknown")
        self.assertIn("check your Kalshi orders", order["note"])
        self.assertTrue(self.db.traded_market(self.t, self.bot_id, "KXTEST-1"))

    def test_the_engine_stops_entering_that_market_and_tells_the_owner(self):
        self.k.silent = True
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        box, sent = SecretBox(self.s.master_key), []
        self.db.save_alert_webhook(self.t, box.seal("https://hooks.slack.test/x"), "hook", "x")
        ctx = EngineContext(self.s, self.db, box, self.md, None, Alerter(self.db, box, post=lambda url, payload: sent.append(payload) or True))
        runner = BotRunner(ctx, self.db.tenant(self.t), self.db.bot(self.t, self.bot_id), self.broker())
        self.db.set_bot_mode(self.t, self.bot_id, "live", "x")
        with self.db.connect() as conn:
            conn.execute("UPDATE bots SET live_confirmed_at = 1 WHERE id = ?", (self.bot_id,))
        runner.bot = self.db.bot(self.t, self.bot_id)
        runner.step(self.md.now)
        self.assertIn("order outcome unknown on KXTEST-1", self.db.bot(self.t, self.bot_id)["status_text"])
        self.k.silent = False
        for _ in range(3):
            runner.step(self.md.now)
        self.assertEqual(self.k.orders, [])                                  # nothing further was sent
        self.assertTrue(any("ORDER OUTCOME UNKNOWN" in str(p) for p in sent))

    def test_after_a_restart_a_resting_order_that_filled_becomes_a_position(self):
        pending = self.broker().buy(self.md.market, "no", 0.95, 2, False, 60)
        self.k.status[pending.exchange_order_id].update(status="executed", fill_count_fp="2")
        markets = self.broker().recover()                                     # a new broker: the engine restarted
        self.assertEqual(markets, ["KXTEST-1"])
        position = self.db.open_positions(self.t, self.bot_id)[0]
        self.assertEqual((position["side"], position["contracts"], round(position["entry_price"], 2)), ("no", 2.0, 0.95))
        self.assertEqual(self.db.orders(self.t, self.bot_id)[0]["status"], "filled")
        self.assertEqual(self.broker().recover(), [])                         # settled once, not twice

    def test_after_a_restart_an_unfilled_resting_order_is_cancelled_at_kalshi(self):
        pending = self.broker().buy(self.md.market, "no", 0.95, 2, False, 60)
        self.broker().recover()
        self.assertEqual(self.k.status[pending.exchange_order_id]["status"], "canceled")
        self.assertEqual(self.db.open_positions(self.t, self.bot_id), [])
        self.assertEqual(self.db.orders(self.t, self.bot_id)[0]["status"], "canceled")

    def test_a_restarted_bot_does_not_enter_a_market_it_already_traded(self):
        broker = self.broker()
        pending = broker.buy(self.md.market, "yes", 0.70, 1, True, 0)
        broker.poll(pending, {})
        position = self.db.open_positions(self.t, self.bot_id)[0]
        broker.sell(position, 0.50, "stop loss")                              # out of the market again
        self.md.quotes["KXTEST-1"] = dict(QUOTE)
        box = SecretBox(self.s.master_key)
        ctx = EngineContext(self.s, self.db, box, self.md, None, Alerter(self.db, box, post=lambda *a: True))
        sent_before = len(self.k.orders)
        runner = BotRunner(ctx, self.db.tenant(self.t), self.db.bot(self.t, self.bot_id), self.broker())
        runner.step(self.md.now)
        self.assertEqual(len(self.k.orders), sent_before)
        self.assertIn("already entered KXTEST-1", self.db.bot(self.t, self.bot_id)["status_text"])

    def test_a_partly_filled_exit_books_the_sold_part_and_keeps_the_rest_open(self):
        broker = self.broker()
        pending = broker.buy(self.md.market, "yes", 0.70, 4, True, 0)
        broker.poll(pending, {})
        position = self.db.open_positions(self.t, self.bot_id)[0]
        real_create = self.k.create_order

        def part_fill(**kw):
            order = real_create(**kw)
            if kw["action"] == "sell":
                order["fill_count_fp"] = "1"
            return order
        self.k.create_order = part_fill
        self.assertIsNone(broker.sell(position, 0.50, "stop loss"))
        still_open = self.db.open_positions(self.t, self.bot_id)
        self.assertEqual([p["contracts"] for p in still_open], [3.0])
        closed = self.db.closed_positions(self.t, self.bot_id)
        self.assertEqual([(p["contracts"], p["exit_reason"]) for p in closed], [(1.0, "stop loss (part)")])
        entry_fee_share = position["entry_fees"] / 4
        self.assertAlmostEqual(closed[0]["pnl_dollars"], 0.48 - 0.07 - 0.70 - entry_fee_share)
        self.assertAlmostEqual(still_open[0]["entry_fees"], position["entry_fees"] * 3 / 4)


class Reconciliation(unittest.TestCase):
    def position(self, market, pnl, contracts=10, reason="settled yes"):
        return {"market_ticker": market, "pnl_dollars": pnl, "contracts": contracts, "exit_reason": reason}

    def settlement(self, ticker, count, cost, revenue_cents, fee="0.000000", side="yes"):
        other = "no" if side == "yes" else "yes"
        return {"ticker": ticker, f"{side}_count_fp": f"{count:.2f}", f"{side}_total_cost_dollars": f"{cost:.6f}",
                f"{other}_count_fp": "0.00", f"{other}_total_cost_dollars": "0.000000",
                "revenue": revenue_cents, "fee_cost": fee, "market_result": "yes"}

    def test_kalshis_row_is_payout_minus_cost_and_fees(self):
        row = reconcile.kalshi_market(self.settlement("M", 10, 9.80, 1000, fee="0.070000"))
        self.assertAlmostEqual(row["pnl"], 10.00 - 9.80 - 0.07)
        self.assertEqual(row["contracts"], 10.0)

    def test_each_kind_of_market_is_told_apart(self):
        report = reconcile.compare(
            [self.position("A-1", 0.20), self.position("B-1", 0.20), self.position("C-1", -0.30, reason="stop loss"),
             self.position("D-1", 0.10)],
            [self.settlement("A-1", 10, 9.80, 1000), self.settlement("B-1", 10, 9.70, 1000),
             self.settlement("C-1", 10, 9.80, 0), self.settlement("E-1", 5, 4.00, 500)])
        verdicts = {r["market"]: r["verdict"] for r in report["rows"]}
        self.assertEqual(verdicts, {"A-1": "match", "B-1": "differs", "C-1": "sold early",
                                    "D-1": "not at Kalshi", "E-1": "not from Tickwise"})
        self.assertEqual((report["compared"], report["matching"], report["outside"]), (2, 1, 1))
        self.assertEqual({r["market"] for r in report["problems"]}, {"B-1", "D-1"})
        self.assertAlmostEqual(report["engine_total"], 0.40)
        self.assertAlmostEqual(report["kalshi_total"], 0.50)
        self.assertAlmostEqual(next(r for r in report["rows"] if r["market"] == "B-1")["difference"], -0.10)

    def test_two_positions_in_one_market_are_added_before_comparing(self):
        report = reconcile.compare([self.position("A-1", 0.10, contracts=5), self.position("A-1", 0.10, contracts=5)],
                                   [self.settlement("A-1", 10, 9.80, 1000)])
        self.assertEqual(report["rows"][0]["verdict"], "match")

    def test_the_page_is_self_host_only_and_needs_a_key(self):
        from tickwise.web import create_app
        s = settings(mode="selfhost")
        client = TestClient(create_app(s), base_url="https://tickwise.test")
        client.post("/login", data={"password": OWNER_PASSWORD})
        page = client.get("/app/reconcile")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Connect and verify a Kalshi key first", page.text)

    @needs_hosted
    def test_the_hosted_service_has_no_such_page(self):
        from tickwise.web import create_app
        app = create_app(settings())
        t = app.state.db.tenant_for_email("a@b.co")
        client = TestClient(app, base_url="https://tickwise.test")
        client.cookies.set("tw_session", app.state.signer.session_cookie(t, "email:a@b.co"))
        self.assertEqual(client.get("/app/reconcile").status_code, 404)


if __name__ == "__main__":
    unittest.main()
