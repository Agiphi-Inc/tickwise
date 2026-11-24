"""Crypto, storage isolation, Kalshi signing, rules, fees, rate limits and risk."""
import base64
import json
import time
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from helpers import FakeMarketData, quote, rsa_pem, settings
from tickwise import fees, risk
from tickwise.crypto import SecretBox, mask
from tickwise.db import Database
from tickwise.kalshi import KeyedClient, best_quotes, sign
from tickwise.ratelimit import RateLimiter
from tickwise.rules import HoldClock, PriceBandRule, choose_side, entry_block, entry_price, exit_signal, parse_rule


class Crypto(unittest.TestCase):
    def test_round_trip_and_wrong_key(self):
        box = SecretBox(SecretBox.new_key())
        sealed = box.seal("-----BEGIN PRIVATE KEY----- secret")
        self.assertNotIn("secret", sealed)
        self.assertEqual(box.open(sealed), "-----BEGIN PRIVATE KEY----- secret")
        with self.assertRaises(ValueError):
            SecretBox(SecretBox.new_key()).open(sealed)
        with self.assertRaises(ValueError):
            SecretBox("")

    def test_rotation_and_mask(self):
        old, new = SecretBox(SecretBox.new_key()), SecretBox(SecretBox.new_key())
        self.assertEqual(new.open(old.rotate(old.seal("x"), new)), "x")
        self.assertEqual(mask("abcdef123456"), "••••••••3456")


class TenantIsolation(unittest.TestCase):
    def setUp(self):
        self.db = Database(settings().database_path)
        self.a = self.db.upsert_tenant_for_slack("TA", "Team A")
        self.b = self.db.upsert_tenant_for_slack("TB", "Team B")
        self.bot = self.db.create_bot(self.a, "a-bot", "kxeth15m", PriceBandRule().model_dump(), "test")

    def test_same_workspace_maps_to_the_same_tenant(self):
        self.assertEqual(self.db.upsert_tenant_for_slack("TA", "Team A renamed"), self.a)
        self.assertEqual(self.db.tenant(self.a)["name"], "Team A renamed")

    def test_another_tenant_cannot_read_or_change_a_bot(self):
        self.assertIsNone(self.db.bot(self.b, self.bot))
        self.assertEqual(self.db.bots(self.b), [])
        for call in (lambda: self.db.set_bot_enabled(self.b, self.bot, True, "x"),
                     lambda: self.db.set_bot_mode(self.b, self.bot, "live", "x"),
                     lambda: self.db.update_bot_rule(self.b, self.bot, "n", "S", {}, "x"),
                     lambda: self.db.delete_bot(self.b, self.bot, "x"),
                     lambda: self.db.create_bot(self.b, "shadow", "S", {}, "x", shadow_of=self.bot)):
            with self.assertRaises(PermissionError):
                call()
        self.assertFalse(self.db.bot(self.a, self.bot)["enabled"])
        self.assertEqual(self.db.bot(self.a, self.bot)["series_ticker"], "KXETH15M")

    def test_positions_orders_pnl_and_audit_are_per_tenant(self):
        self.db.open_position(self.a, self.bot, "paper", "M", "yes", 1, 0.9)
        self.db.record_order(self.a, self.bot, "paper", "o1", "M", "yes", "buy", 0.9, 1, "filled")
        self.assertEqual(self.db.open_positions(self.b), [])
        self.assertEqual(self.db.orders(self.b), [])
        self.assertEqual(self.db.realized_pnl(self.b, 0), 0.0)
        self.assertFalse(any(e["action"] == "bot_created" for e in self.db.audit_entries(self.b)))

    def test_mode_change_stops_the_bot_and_records_confirmation(self):
        self.db.set_bot_enabled(self.a, self.bot, True, "x")
        self.db.set_bot_mode(self.a, self.bot, "live", "x")
        bot = self.db.bot(self.a, self.bot)
        self.assertFalse(bot["enabled"])
        self.assertIsNotNone(bot["live_confirmed_at"])
        self.db.set_bot_mode(self.a, self.bot, "paper", "x")
        self.assertIsNone(self.db.bot(self.a, self.bot)["live_confirmed_at"])

    def test_a_bot_holding_a_position_cannot_be_deleted(self):
        self.db.open_position(self.a, self.bot, "paper", "M", "yes", 1, 0.9)
        with self.assertRaises(ValueError):
            self.db.delete_bot(self.a, self.bot, "x")


class KalshiSigning(unittest.TestCase):
    def test_signature_verifies_over_timestamp_method_and_path(self):
        key, pem = rsa_pem()
        sig = sign(key, "1700000000000", "get", "/trade-api/v2/portfolio/balance")
        key.public_key().verify(base64.b64decode(sig), b"1700000000000GET/trade-api/v2/portfolio/balance",
                                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                                hashes.SHA256())

    def _client(self):
        _, pem = rsa_pem()
        sent = []

        class Http:
            def request(self, method, url, headers=None, json=None):
                sent.append((method, url, headers, json))

                class R:
                    status_code, content = 200, b"{}"

                    def json(self):
                        return {"order": {"order_id": "ex1"}}
                return R()
        return KeyedClient("https://api.test/trade-api/v2", "KEYID", pem, http=Http()), sent

    def test_order_payload_maps_outcome_to_the_yes_book(self):
        client, sent = self._client()
        client.create_order(ticker="M", side="no", action="buy", contracts=3, price=0.96, client_order_id="c1",
                            post_only=True, expiration_ts=1700000060.7)
        method, url, headers, body = sent[-1]
        self.assertEqual((method, url), ("POST", "https://api.test/trade-api/v2/portfolio/events/orders"))
        self.assertEqual(body["side"], "ask")              # buying NO = selling YES
        self.assertEqual(body["price"], "0.0400")          # YES-denominated
        self.assertEqual((body["count"], body["post_only"], body["expiration_time"], body["exchange_index"]), ("3", True, 1700000060, -1))
        self.assertEqual(headers["KALSHI-ACCESS-KEY"], "KEYID")
        client.create_order(ticker="M", side="yes", action="sell", contracts=1, price=0.5, client_order_id="c2", reduce_only=True)
        self.assertEqual((sent[-1][3]["side"], sent[-1][3]["price"], sent[-1][3]["reduce_only"]), ("ask", "0.5000", True))

    def test_query_string_is_not_signed_and_key_never_printed(self):
        client, sent = self._client()
        client.cancel_order("ex1", "M")
        self.assertIn("?market_ticker=M&exchange_index=-1", sent[-1][1])
        self.assertNotIn("PRIVATE", repr(client))

    def test_best_quotes(self):
        q = best_quotes({"yes_dollars": [["0.9500", "10"], ["0.9600", "3"], ["0.9700", "0"]], "no_dollars": [["0.0300", "5"]]})
        self.assertEqual(q, {"yes_bid": 0.96, "no_bid": 0.03, "yes_ask": 0.97, "no_ask": 0.04})
        self.assertEqual(best_quotes({})["yes_ask"], None)


class Rules(unittest.TestCase):
    def test_validation(self):
        with self.assertRaises(Exception):
            PriceBandRule(min_price=0.8, max_price=0.7)
        with self.assertRaises(Exception):
            parse_rule({"rule_type": "python_code"})
        self.assertTrue(PriceBandRule().holds_to_settlement)
        self.assertFalse(PriceBandRule(stop_loss=0.2).holds_to_settlement)

    def test_choose_side(self):
        q = quote(0.95, 0.96)                       # yes ask .96, no ask .05
        self.assertEqual(choose_side(PriceBandRule(min_price=0.95, max_price=0.99), q), "yes")
        self.assertEqual(choose_side(PriceBandRule(side="underdog", min_price=0.01, max_price=0.1), q), "no")
        self.assertIsNone(choose_side(PriceBandRule(min_price=0.5, max_price=0.9), q))
        self.assertIsNone(choose_side(PriceBandRule(), {"yes_ask": None, "no_ask": 0.5}))

    def test_entry_window_and_spread(self):
        r = PriceBandRule(start_shield_seconds=120, end_shield_seconds=300, max_spread=0.02)
        self.assertEqual(entry_block(r, quote(0.95, 0.96), 299, 500), "end shield")
        self.assertEqual(entry_block(r, quote(0.95, 0.96), 600, 60), "start shield")
        self.assertEqual(entry_block(r, quote(0.90, 0.96), 600, 300), "spread too wide")
        self.assertIsNone(entry_block(r, quote(0.95, 0.96), 600, 300))

    def test_hold_clock(self):
        c = HoldClock()
        self.assertEqual(c.update("M", "yes", 100), 0.0)
        for t in range(102, 160, 2):
            c.update("M", "yes", t)
        self.assertEqual(c.update("M", "yes", 160), 60.0)
        self.assertEqual(c.update("M", "yes", 200), 0.0)    # unobserved for 40 s: restart
        self.assertEqual(c.update("M", "no", 201), 0.0)
        self.assertEqual(c.update("M", None, 202), 0.0)

    def test_prices_and_exits(self):
        resting, taker = PriceBandRule(), PriceBandRule(order_type="taker")
        self.assertEqual(entry_price(resting, "yes", {"yes_bid": 0.957, "yes_ask": 0.96}), 0.95)
        self.assertIsNone(entry_price(resting, "yes", {"yes_bid": 0.96, "yes_ask": 0.96}))
        self.assertEqual(entry_price(taker, "yes", {"yes_bid": 0.95, "yes_ask": 0.96}), 0.96)
        pos = {"entry_price": 0.70}
        self.assertEqual(exit_signal(PriceBandRule(take_profit=0.1), pos, 0.80, 500), "take profit")
        self.assertEqual(exit_signal(PriceBandRule(stop_loss=0.2), pos, 0.50, 500), "stop loss")
        self.assertEqual(exit_signal(PriceBandRule(exit_seconds_before_close=60), pos, 0.7, 30), "timed exit")
        self.assertIsNone(exit_signal(PriceBandRule(), pos, 0.01, 1))


class Fees(unittest.TestCase):
    def test_schedule(self):
        self.assertEqual(fees.order_fee(0.50, 1, taker=True), 0.02)       # ceil(0.0175)
        self.assertEqual(fees.order_fee(0.96, 1, taker=False), 0.0)
        self.assertEqual(fees.order_fee(0.50, 100, taker=False, fee_type="quadratic_with_maker_fees"), 0.44)


class RateLimits(unittest.TestCase):
    def test_buckets_are_per_tenant_and_balance_is_one_per_second(self):
        now = [0.0]
        slept = []
        limiter = RateLimiter(clock=lambda: now[0], sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)), safety=1.0)
        limiter.acquire("A:balance", 1)
        self.assertEqual(slept, [])
        limiter.acquire("A:balance", 1)
        self.assertAlmostEqual(sum(slept), 1.0)
        slept.clear()
        limiter.acquire("B:balance", 1)                     # other tenant unaffected
        self.assertEqual(slept, [])


class Risk(unittest.TestCase):
    def setUp(self):
        self.s = settings(live=True)
        self.db = Database(self.s.database_path)
        self.t = self.db.upsert_tenant_for_slack("T", "T")
        self.bot_id = self.db.create_bot(self.t, "b", "S", {}, "x")

    def block(self, rule=None, cash=100.0, live_platform=True):
        s = self.s if live_platform else settings(live=False)
        return risk.entry_block(self.db, s, self.db.tenant(self.t), self.db.bot(self.t, self.bot_id), rule or PriceBandRule(), 0.95, cash)

    def test_order_of_checks(self):
        self.assertIsNone(self.block())
        self.assertEqual(self.block(cash=0.5), "not enough cash for this order")
        self.db.set_bot_mode(self.t, self.bot_id, "live", "x")
        self.assertEqual(self.block(live_platform=False), "real-money trading is switched off on this platform")
        self.assertIsNone(self.block())
        self.db.set_emergency_stop(self.t, True, "x")
        self.assertEqual(self.block(), "emergency stop is on")

    def test_daily_limits(self):
        p = self.db.open_position(self.t, self.bot_id, "live", "M", "yes", 1, 0.96)
        self.db.close_position(self.t, p, 0.0, "settled no", -0.96)
        self.assertEqual(self.block(PriceBandRule(max_daily_loss_dollars=0.5)), "this bot's daily loss limit is reached")
        self.db.set_bot_mode(self.t, self.bot_id, "live", "x")
        self.db.set_account_daily_loss(self.t, 0.9, "x")
        self.assertEqual(self.block(), "the account-wide daily loss limit is reached")
        self.assertEqual(self.block(PriceBandRule(contracts=10_000)), "lot size above the platform limit of 100")


if __name__ == "__main__":
    unittest.main()
