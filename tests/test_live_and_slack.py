"""The live broker against a fake Kalshi, and the Slack install flow."""
import unittest

from fastapi.testclient import TestClient

from helpers import FakeMarketData, quote, settings, needs_hosted
from tickwise.brokers import LiveBroker
from tickwise.db import Database
from tickwise.kalshi import KalshiError


class FakeKalshi:
    def __init__(self):
        self.orders, self.status, self.cash = [], {}, 50.0
        self.reject_cross = False

    def balance_dollars(self):
        return self.cash

    def create_order(self, **kw):
        if self.reject_cross and kw.get("post_only"):
            raise KalshiError(400, "invalid_order", "invalid order", "post only cross")
        self.orders.append(kw)
        oid = f"ex{len(self.orders)}"
        if kw["time_in_force"] == "immediate_or_cancel":
            self.status[oid] = {"order_id": oid, "status": "executed", "fill_count_fp": str(kw["contracts"])}
        else:
            self.status[oid] = {"order_id": oid, "status": "resting", "fill_count_fp": "0"}
        return self.status[oid]

    def get_order(self, oid):
        return self.status[oid]

    def cancel_order(self, oid, ticker):
        if self.status[oid]["status"] == "resting":
            self.status[oid]["status"] = "canceled"

    def fills(self, oid, ticker):
        order = next(o for i, o in enumerate(self.orders, 1) if f"ex{i}" == oid)
        q = float(self.status[oid]["fill_count_fp"])
        yes = order["price"] if order["side"] == "yes" else 1 - order["price"]
        return [{"count_fp": str(q), "yes_price_dollars": str(yes), "fee_cost_dollars": "0"}] if q else []


class Live(unittest.TestCase):
    def setUp(self):
        s = settings(live=True)
        self.db = Database(s.database_path)
        self.t = self.db.upsert_tenant_for_slack("T", "T")
        self.bot_id = self.db.create_bot(self.t, "b", "KXTEST", {}, "x")
        self.md = FakeMarketData()
        self.k = FakeKalshi()
        self.broker = LiveBroker(self.db, self.md, self.t, self.db.bot(self.t, self.bot_id), self.k, clock=lambda: self.md.now)

    def test_resting_order_is_post_only_with_an_exchange_expiry_and_fills(self):
        pending = self.broker.buy(self.md.market, "no", 0.95, 2, False, 60)
        sent = self.k.orders[0]
        self.assertEqual((sent["post_only"], sent["expiration_ts"], sent["action"], sent["side"]), (True, int(self.md.now + 60), "buy", "no"))
        self.assertEqual(self.broker.poll(pending, {}), ("open", None))
        self.k.status[pending.exchange_order_id].update(status="executed", fill_count_fp="2")
        state, position_id = self.broker.poll(pending, {})
        self.assertEqual(state, "filled")
        pos = self.db.open_positions(self.t, self.bot_id)[0]
        self.assertEqual((pos["side"], pos["contracts"], round(pos["entry_price"], 4)), ("no", 2.0, 0.95))
        self.assertAlmostEqual(self.broker.settle(pos, "no"), 0.10)

    def test_an_unfilled_bid_is_cancelled_after_its_expiry(self):
        pending = self.broker.buy(self.md.market, "yes", 0.95, 1, False, 30)
        self.md.now += 40
        self.assertEqual(self.broker.poll(pending, {}), ("expired", None))
        self.assertEqual(self.k.status[pending.exchange_order_id]["status"], "canceled")
        self.assertEqual(self.db.open_positions(self.t, self.bot_id), [])

    def test_a_crossing_bid_is_recorded_as_rejected_not_an_error(self):
        self.k.reject_cross = True
        self.assertIsNone(self.broker.buy(self.md.market, "yes", 0.96, 1, False, 30))
        self.assertEqual(self.db.orders(self.t, self.bot_id)[0]["note"], "post only would cross")

    def test_exit_is_reduce_only_and_marketable(self):
        pending = self.broker.buy(self.md.market, "yes", 0.70, 1, True, 0)
        self.broker.poll(pending, {})
        pos = self.db.open_positions(self.t, self.bot_id)[0]
        pnl = self.broker.sell(pos, 0.50, "stop loss")
        sell = self.k.orders[-1]
        self.assertEqual((sell["action"], sell["reduce_only"], sell["price"], sell["time_in_force"]), ("sell", True, 0.48, "immediate_or_cancel"))
        self.assertAlmostEqual(pnl, 0.48 - 0.70)


class SlackInstall(unittest.TestCase):
    @needs_hosted
    def test_install_creates_one_tenant_per_workspace_and_seals_secrets(self):
        from tickwise.web import create_app

        class Http:
            def post(self, url, data=None):
                class R:
                    status_code = 200

                    def json(self):
                        return {"ok": True, "access_token": "xoxb-secret", "team": {"id": "T9", "name": "Nine"},
                                "authed_user": {"id": "U9"},
                                "incoming_webhook": {"url": "https://hooks.slack.test/T9/B/secret", "channel": "#trading"}}
                return R()
        s = settings()
        app = create_app(s, http=Http())
        client = TestClient(app, base_url="https://tickwise.test")
        bad = client.get("/slack/oauth/callback", params={"code": "c", "state": "forged"})
        self.assertIn("cancelled", bad.text)
        res = client.get("/slack/oauth/callback", params={"code": "c", "state": app.state.signer.oauth_state()})
        self.assertIn("#trading", res.text)
        tenant = app.state.db.tenant_for_slack("T9")
        install = app.state.db.slack_install(tenant["id"])
        self.assertNotIn("secret", install["webhook_url_sealed"] + install["bot_token_sealed"])
        self.assertEqual(app.state.box.open(install["webhook_url_sealed"]), "https://hooks.slack.test/T9/B/secret")
        client.get("/slack/oauth/callback", params={"code": "c", "state": app.state.signer.oauth_state()})
        workspaces = [t for t in app.state.db.all_tenant_ids() if t != app.state.db.DEMO_TENANT]
        self.assertEqual(len(workspaces), 1)


if __name__ == "__main__":
    unittest.main()
