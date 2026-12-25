"""Tests for the read-only Polymarket adapter (Gamma catalog + CLOB order books + paper mode)."""
import json
import unittest
from datetime import datetime, timezone

import httpx
from fastapi.testclient import TestClient

from helpers import OWNER_PASSWORD, settings
from tickwise import alerts, fees, polymarket
from tickwise.brokers import PaperBroker
from tickwise.crypto import SecretBox
from tickwise.db import Database
from tickwise.engine import BotRunner, EngineContext
from tickwise.feed import Feed, FeedStore, SharedMarketData
from tickwise.marketdata import MarketData
from tickwise.ratelimit import RateLimiter
from tickwise.rules import PriceBandRule
from tickwise.web import create_app


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _fake_http(routes: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.url.host, request.url.path, tuple(sorted(request.url.params.items())))
        fallback = (request.url.host, request.url.path)
        payload = routes.get(key, routes.get(fallback))
        if payload is None:
            return httpx.Response(404, json={"error": "not found"})
        if isinstance(payload, tuple):
            status, body = payload
            return httpx.Response(status, json=body)
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


class PolymarketUnitTests(unittest.TestCase):
    def test_ticker_normalization_and_validation(self):
        self.assertTrue(polymarket.is_polymarket("POLY:btc-updown-15m"))
        self.assertTrue(polymarket.is_polymarket("poly:BTC-UpDown-15M"))
        self.assertFalse(polymarket.is_polymarket("KXBTC15M"))
        self.assertEqual(polymarket.normalize_ticker("poly:BTC-UpDown-15M"), "POLY:btc-updown-15m")
        self.assertEqual(polymarket.normalize_ticker("kxbtc15m"), "KXBTC15M")
        self.assertTrue(polymarket.valid_ticker("POLY:btc-updown-15m"))
        self.assertTrue(polymarket.valid_ticker("KXBTC15M"))
        self.assertFalse(polymarket.valid_ticker("POLY:"))
        self.assertFalse(polymarket.valid_ticker("POLY:bad slug with spaces"))
        self.assertFalse(polymarket.valid_ticker("POLY:../etc/passwd"))

    def test_best_quotes_handles_unsorted_clob_levels(self):
        book = {
            "bids": [
                {"price": "0.48", "size": "300.0"},
                {"price": "0.62", "size": "40.0"},
                {"price": "0.65", "size": "0"},       # zero size ignored
                {"price": "0.55", "size": "120.0"},
            ],
            "asks": [
                {"price": "0.99", "size": "3.0"},
                {"price": "0.64", "size": "80.0"},
                {"price": "0.70", "size": "50.0"},
            ],
        }
        q = polymarket.best_quotes(book)
        self.assertEqual(q["yes_bid"], 0.62)
        self.assertEqual(q["yes_ask"], 0.64)
        self.assertEqual(q["no_bid"], 0.36)
        self.assertEqual(q["no_ask"], 0.38)

    def test_polymarket_fee_schedule(self):
        # Makers always pay 0% on Polymarket.
        self.assertEqual(fees.order_fee(0.50, 100, taker=False, fee_type="polymarket_005"), 0.0)
        self.assertEqual(fees.order_fee(0.50, 100, taker=False, fee_type="polymarket_001"), 0.0)
        # Takers pay C * theta * p * (1 - p). At p=0.50, 100 shares -> $1.25 (theta=0.05) or $0.25 (theta=0.01).
        self.assertAlmostEqual(fees.order_fee(0.50, 100, taker=True, fee_type="polymarket_005"), 1.25, places=4)
        self.assertAlmostEqual(fees.order_fee(0.50, 100, taker=True, fee_type="polymarket_001"), 0.25, places=4)
        self.assertEqual(fees.order_fee(0.50, 100, taker=True, fee_type="polymarket_free"), 0.0)
        # Kalshi fee schedule unchanged.
        self.assertEqual(fees.order_fee(0.50, 100, taker=True, fee_type="quadratic"), 1.75)

    def test_settlement_detection_waits_for_final_prices(self):
        # Open market -> None
        self.assertIsNone(polymarket._settlement_result({"closed": False, "outcomePrices": '["1", "0"]'}))
        # Closed but disputed/intermediate -> None
        self.assertIsNone(polymarket._settlement_result({"closed": True, "outcomePrices": '["0.5", "0.5"]'}))
        # Resolved Yes/Up -> "yes"
        self.assertEqual(
            polymarket._settlement_result({"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0"]'}),
            "yes",
        )
        # Resolved reversed outcomes ["No", "Yes"] where No=1 -> "no"
        self.assertEqual(
            polymarket._settlement_result({"closed": True, "outcomes": '["No", "Yes"]', "outcomePrices": '["1", "0"]'}),
            "no",
        )


class PolymarketIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.routes = {
            ("gamma-api.polymarket.com", "/series", (("slug", "btc-up-or-down-15m"),)): [
                {"id": "series-btc-15m", "slug": "btc-up-or-down-15m"}
            ],
            (
                "gamma-api.polymarket.com",
                "/events",
                (("active", "true"), ("closed", "false"), ("limit", "20"), ("series_id", "series-btc-15m")),
            ): [
                {
                    "id": "ev-1",
                    "slug": "btc-updown-15m-1800000000",
                    "markets": [
                        {
                            "slug": "btc-updown-15m-next",
                            "question": "Bitcoin Up or Down - 15m",
                            "active": True,
                            "closed": False,
                            "enableOrderBook": True,
                            "startDate": _iso(self.now - 300),
                            "endDate": _iso(self.now + 600),
                            "outcomes": '["Up", "Down"]',
                            "clobTokenIds": '["tok_yes_1", "tok_no_1"]',
                            "category": "Crypto",
                        },
                        {
                            "slug": "btc-updown-15m-later",
                            "question": "Bitcoin Up or Down - 15m (later)",
                            "active": True,
                            "closed": False,
                            "enableOrderBook": True,
                            "startDate": _iso(self.now - 100),
                            "endDate": _iso(self.now + 1500),
                            "outcomes": '["Up", "Down"]',
                            "clobTokenIds": '["tok_yes_2", "tok_no_2"]',
                            "category": "Crypto",
                        },
                    ],
                }
            ],
            ("clob.polymarket.com", "/book", (("token_id", "tok_yes_1"),)): {
                "bids": [{"price": "0.66", "size": "50"}],
                "asks": [{"price": "0.68", "size": "50"}],
            },
            ("clob.polymarket.com", "/ok"): "OK",
            ("gamma-api.polymarket.com", "/markets/slug/btc-updown-15m-next"): {
                "slug": "btc-updown-15m-next",
                "question": "Bitcoin Up or Down - 15m",
                "closed": False,
                "outcomes": '["Up", "Down"]',
                "outcomePrices": '["0.67", "0.33"]',
                "clobTokenIds": '["tok_yes_1", "tok_no_1"]',
            },
        }
        self.poly = polymarket.PolymarketPublicClient(http=_fake_http(self.routes))

    def test_marketdata_routes_polymarket_independently_of_kalshi(self):
        class DownKalshi:
            def exchange_status(self):
                return {"trading_active": False}

            def open_markets(self, series):
                return []

        clock = [self.now]
        md = MarketData(DownKalshi(), clock=lambda: clock[0], polymarket_client=self.poly)

        # Kalshi is in maintenance, Polymarket is live.
        self.assertFalse(md.trading_active())
        self.assertTrue(md.trading_active(series_ticker="POLY:btc-updown-15m"))

        # Picks the soonest-closing open Polymarket market.
        market = md.current_market("POLY:btc-updown-15m")
        self.assertIsNotNone(market)
        self.assertEqual(market["ticker"], "POLY:btc-updown-15m-next")

        # Reads live CLOB quotes and maps Polymarket fee category.
        q = md.quote(market["ticker"])
        self.assertEqual(q["yes_bid"], 0.66)
        self.assertEqual(q["yes_ask"], 0.68)
        self.assertEqual(md.fee_type("POLY:btc-updown-15m"), "polymarket_005")
        self.assertIsNone(md.result(market["ticker"]))

    def test_end_to_end_paper_bot_and_feed_on_polymarket(self):
        cfg = settings(live=True)
        db = Database(cfg.database_path)
        box = SecretBox(cfg.master_key)
        tenant_id = db.ensure_local_tenant()
        tenant = db.tenant(tenant_id)
        rule = PriceBandRule(side="favourite", min_price=0.60, max_price=0.75, order_type="taker",
                             contracts=10, start_shield_seconds=0, end_shield_seconds=60, hold_seconds=0).model_dump()
        bot_id = db.create_bot(tenant["id"], "Poly BTC 15m", "POLY:btc-updown-15m", rule, "owner")
        db.set_bot_enabled(tenant["id"], bot_id, True, "owner")
        bot = db.bot(tenant["id"], bot_id)

        class DownKalshi:
            def exchange_status(self):
                return {"trading_active": False}

        clock = [self.now]
        md = MarketData(DownKalshi(), clock=lambda: clock[0], polymarket_client=self.poly)
        store = FeedStore(cfg.data_dir / "feed.db")
        feed = Feed(md, db, store, clock=lambda: clock[0])
        feed.step()
        shared = SharedMarketData(store, clock=lambda: clock[0])

        ctx = EngineContext(cfg, db, box, shared, RateLimiter(), alerts.Alerter(db, box))
        broker, err = ctx.broker_for(tenant, bot)
        self.assertIsNone(err)
        self.assertIsInstance(broker, PaperBroker)

        runner = BotRunner(ctx, tenant, bot, broker)
        runner.step(clock[0])

        # Entered YES at $0.68 (10 contracts) even while Kalshi was in maintenance.
        positions = db.open_positions(tenant["id"], bot_id)
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["market_ticker"], "POLY:btc-updown-15m-next")
        self.assertEqual(positions[0]["side"], "yes")
        expected_fee = round(0.05 * 10 * 0.68 * 0.32, 4)
        self.assertAlmostEqual(positions[0]["entry_fees"], expected_fee, places=4)

        # Resolve the market as YES and step feed + runner to settle.
        self.routes[("gamma-api.polymarket.com", "/markets/slug/btc-updown-15m-next")] = {
            "slug": "btc-updown-15m-next",
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["tok_yes_1", "tok_no_1"]',
        }
        clock[0] += 15.0
        feed.step()
        runner.step(clock[0])

        closed = db.closed_positions(tenant["id"], bot_id)
        self.assertEqual(len(closed), 1)
        self.assertAlmostEqual(closed[0]["pnl_dollars"], (1.0 - 0.68) * 10 - expected_fee, places=4)

        # Safety guard: Polymarket bots can NEVER switch to live mode in the engine.
        bot_live = dict(bot, mode="live", live_confirmed_at=clock[0])
        broker_live, reason = ctx.broker_for(tenant, bot_live)
        self.assertIsNone(broker_live)
        self.assertIn("paper-only", reason)

    def test_web_allows_polymarket_paper_bot_and_blocks_live_mode(self):
        cfg = settings(live=True)
        app = create_app(cfg)
        client = TestClient(app, base_url="https://tickwise.test")
        resp = client.post("/login", data={"password": OWNER_PASSWORD}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)

        page = client.get("/app/bots/new")
        self.assertEqual(page.status_code, 200)
        import re
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

        created = client.post("/app/bots/new", data={
            "csrf": csrf, "name": "Poly Test", "series_ticker": "poly:BTC-UpDown-15M",
            "side": "favourite", "min_price": "0.60", "max_price": "0.75",
        }, follow_redirects=False)
        self.assertEqual(created.status_code, 303)
        bot_url = created.headers["location"].split("?")[0]
        detail = client.get(bot_url)
        self.assertIn("POLY:btc-updown-15m", detail.text)
        self.assertIn("Polymarket bots read live public CLOB order books", detail.text)

        # Attempt to force live mode via POST -> refused.
        csrf2 = re.search(r'name="csrf" value="([^"]+)"', detail.text).group(1)
        live_try = client.post(f"{bot_url}/mode", data={"csrf": csrf2, "mode": "live", "confirm": "REAL MONEY"},
                               follow_redirects=False)
        self.assertEqual(live_try.status_code, 303)
        self.assertIn("paper-only", live_try.headers["location"])


if __name__ == "__main__":
    unittest.main()
