"""Paper and live brokers behind one interface, so a bot's logic is identical in both.

PaperBroker fills against Kalshi's real order book with a pessimistic model: a resting bid
fills only when the side's best bid later trades BELOW it (or the ask comes down to it);
a taker order fills at the ask. Fees follow Kalshi's schedule. Settlement uses the
market's real result.

LiveBroker places real orders with the tenant's own key. It is only ever constructed when
the platform switch, the bot's live confirmation and the tenant's verified credentials all
allow it (engine.py), and every order passes risk.entry_block first.
"""
import time
import uuid

from . import fees
from .kalshi import KalshiError

SELL_SLIPPAGE = 0.02


class PendingOrder:
    def __init__(self, order_id, market, side, price, contracts, taker, expires_at, exchange_order_id=None):
        self.order_id, self.market, self.side, self.price = order_id, market, side, price
        self.contracts, self.taker, self.expires_at = contracts, taker, expires_at
        self.exchange_order_id = exchange_order_id


class PaperBroker:
    mode = "paper"

    def __init__(self, db, market_data, tenant_id, bot, clock=time.time):
        self.db, self.md, self.tenant_id, self.bot, self.clock = db, market_data, tenant_id, bot, clock

    def cash(self):
        bot = self.db.bot(self.tenant_id, self.bot["id"])
        return float(bot["paper_balance_dollars"]) if bot else 0.0

    def _fee(self, price, contracts, taker):
        return fees.order_fee(price, contracts, taker=taker, fee_type=self.md.fee_type(self.bot["series_ticker"]))

    def buy(self, market, side, price, contracts, taker, rest_seconds):
        order_id = "o_" + uuid.uuid4().hex[:16]
        self.db.record_order(self.tenant_id, self.bot["id"], self.mode, order_id, market["ticker"], side, "buy",
                             price, contracts, "resting" if not taker else "submitted")
        pending = PendingOrder(order_id, market, side, price, contracts, taker,
                               self.clock() + (0 if taker else rest_seconds))
        if taker:
            return self._fill(pending, price)
        return pending

    def poll(self, pending, quote):
        """Returns ('filled', position_id) | ('open', None) | ('expired', None)."""
        bid, ask = quote.get(f"{pending.side}_bid"), quote.get(f"{pending.side}_ask")
        if (bid is not None and bid < pending.price - 1e-9) or (ask is not None and ask <= pending.price + 1e-9):
            return self._fill(pending, pending.price)
        if self.clock() >= pending.expires_at:
            self.db.update_order(self.tenant_id, pending.order_id, status="canceled", note="expired unfilled")
            return ("expired", None)
        return ("open", None)

    def _fill(self, pending, price):
        fee = self._fee(price, pending.contracts, pending.taker)
        self.db.update_order(self.tenant_id, pending.order_id, status="filled", filled=pending.contracts)
        self.db.adjust_paper_balance(self.tenant_id, self.bot["id"], -(price * pending.contracts + fee))
        position_id = self.db.open_position(self.tenant_id, self.bot["id"], self.mode, pending.market["ticker"],
                                            pending.side, pending.contracts, price, fee)
        return ("filled", position_id)

    def cancel(self, pending):
        self.db.update_order(self.tenant_id, pending.order_id, status="canceled", note="canceled by engine")

    def sell(self, position, bid, reason):
        price = max(0.01, bid)
        fee = self._fee(price, position["contracts"], True)
        proceeds = price * position["contracts"] - fee
        pnl = proceeds - position["entry_price"] * position["contracts"] - position["entry_fees"]
        self.db.record_order(self.tenant_id, self.bot["id"], self.mode, "o_" + uuid.uuid4().hex[:16],
                             position["market_ticker"], position["side"], "sell", price, position["contracts"], "filled")
        self.db.adjust_paper_balance(self.tenant_id, self.bot["id"], proceeds)
        self.db.close_position(self.tenant_id, position["id"], price, reason, pnl)
        return pnl

    def settle(self, position, result):
        payout = 1.0 if result == position["side"] else 0.0
        pnl = (payout - position["entry_price"]) * position["contracts"] - position["entry_fees"]
        self.db.adjust_paper_balance(self.tenant_id, self.bot["id"], payout * position["contracts"])
        self.db.close_position(self.tenant_id, position["id"], payout, f"settled {result}", pnl)
        return pnl


class LiveBroker:
    mode = "live"

    def __init__(self, db, market_data, tenant_id, bot, client, clock=time.time):
        self.db, self.md, self.tenant_id, self.bot, self.client, self.clock = db, market_data, tenant_id, bot, client, clock
        self._cash = (0.0, None)

    def cash(self):
        at, value = self._cash
        if value is None or self.clock() - at > 60:
            value = self.client.balance_dollars()
            self._cash = (self.clock(), value)
        return value

    def buy(self, market, side, price, contracts, taker, rest_seconds):
        order_id = "o_" + uuid.uuid4().hex[:16]
        self.db.record_order(self.tenant_id, self.bot["id"], self.mode, order_id, market["ticker"], side, "buy",
                             price, contracts, "submitted")
        expires_at = None if taker else int(min(self.clock() + rest_seconds, market["close_ts"] - 60))
        try:
            order = self.client.create_order(
                ticker=market["ticker"], side=side, action="buy", contracts=contracts, price=price,
                client_order_id=order_id, post_only=not taker,
                time_in_force="immediate_or_cancel" if taker else "good_till_canceled", expiration_ts=expires_at)
        except KalshiError as exc:
            reason = "post only would cross" if "post only" in str(exc.details or "") else f"{exc.code}: {exc.message}"
            self.db.update_order(self.tenant_id, order_id, status="rejected", note=reason[:200])
            return None
        pending = PendingOrder(order_id, market, side, price, contracts, taker, expires_at or self.clock(),
                               exchange_order_id=order.get("order_id"))
        self.db.update_order(self.tenant_id, order_id, status="resting", exchange_order_id=pending.exchange_order_id)
        return pending

    def poll(self, pending, quote):
        order = self.client.get_order(pending.exchange_order_id)
        status = str(order.get("status", "")).lower()
        filled = float(order.get("fill_count_fp") or order.get("fill_count") or 0)
        if status in ("resting", "pending") and self.clock() < (pending.expires_at or 0) + 5:
            return ("open", None)
        if status in ("resting", "pending"):
            try:
                self.client.cancel_order(pending.exchange_order_id, pending.market["ticker"])
            except KalshiError:
                pass
            order = self.client.get_order(pending.exchange_order_id)
            filled = float(order.get("fill_count_fp") or order.get("fill_count") or 0)
        if filled <= 0:
            self.db.update_order(self.tenant_id, pending.order_id, status="canceled", note="expired unfilled")
            return ("expired", None)
        price, fee = self._fill_price_and_fees(pending)
        self.db.update_order(self.tenant_id, pending.order_id, status="filled", filled=filled)
        self._cash = (0.0, None)
        position_id = self.db.open_position(self.tenant_id, self.bot["id"], self.mode, pending.market["ticker"],
                                            pending.side, filled, price, fee)
        return ("filled", position_id)

    def _fill_price_and_fees(self, pending):
        rows = self.client.fills(pending.exchange_order_id, pending.market["ticker"])
        count = cost = fee = 0.0
        for f in rows:
            q = float(f.get("count_fp") or f.get("count") or 0)
            yes_price = float(f.get("yes_price_dollars") or 0)
            cost += q * (yes_price if pending.side == "yes" else 1.0 - yes_price)
            count += q
            fee += float(f.get("fee_cost_dollars") or 0)
        return ((cost / count) if count else pending.price), fee

    def cancel(self, pending):
        try:
            self.client.cancel_order(pending.exchange_order_id, pending.market["ticker"])
        finally:
            self.db.update_order(self.tenant_id, pending.order_id, status="canceled", note="canceled by engine")

    def sell(self, position, bid, reason):
        price = max(0.01, round(bid - SELL_SLIPPAGE, 2))
        order_id = "o_" + uuid.uuid4().hex[:16]
        self.db.record_order(self.tenant_id, self.bot["id"], self.mode, order_id, position["market_ticker"],
                             position["side"], "sell", price, position["contracts"], "submitted")
        order = self.client.create_order(
            ticker=position["market_ticker"], side=position["side"], action="sell", contracts=position["contracts"],
            price=price, client_order_id=order_id, time_in_force="immediate_or_cancel", reduce_only=True)
        filled = float(order.get("fill_count_fp") or order.get("fill_count") or 0)
        if filled < position["contracts"]:
            self.db.update_order(self.tenant_id, order_id, status="canceled", filled=filled, note="exit not fully filled; retrying")
            return None
        rows = self.client.fills(order.get("order_id"), position["market_ticker"])
        proceeds = sum(float(f.get("count_fp") or 0) * (float(f.get("yes_price_dollars") or 0) if position["side"] == "yes"
                       else 1.0 - float(f.get("yes_price_dollars") or 0)) for f in rows) or price * filled
        fee = sum(float(f.get("fee_cost_dollars") or 0) for f in rows)
        pnl = proceeds - fee - position["entry_price"] * position["contracts"] - position["entry_fees"]
        self.db.update_order(self.tenant_id, order_id, status="filled", filled=filled, exchange_order_id=order.get("order_id"))
        self.db.close_position(self.tenant_id, position["id"], proceeds / filled, reason, pnl)
        self._cash = (0.0, None)
        return pnl

    def settle(self, position, result):
        payout = 1.0 if result == position["side"] else 0.0
        pnl = (payout - position["entry_price"]) * position["contracts"] - position["entry_fees"]
        self.db.close_position(self.tenant_id, position["id"], payout, f"settled {result}", pnl)
        self._cash = (0.0, None)
        return pnl
