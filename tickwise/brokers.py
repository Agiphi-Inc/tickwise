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


class OrderOutcomeUnknown(Exception):
    """A real order was sent and the exchange gave no clear answer. It may or may not exist."""


def _count(row) -> float:
    return float(row.get("count_fp") or row.get("count") or 0)


def _fee(row) -> float:
    return float(row.get("fee_cost") or row.get("fee_cost_dollars") or 0)


def _side_price(row, side) -> float:
    yes_price = float(row.get("yes_price_dollars") or 0)
    return yes_price if side == "yes" else 1.0 - yes_price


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

    def recover(self) -> list:
        """Paper orders are simulated in memory; ones left open by a restart are simply closed."""
        markets = []
        for order in self.db.unresolved_orders(self.tenant_id, self.bot["id"], self.mode):
            self.db.update_order(self.tenant_id, order["id"], status="canceled", note="cancelled after a restart")
            markets.append(order["market_ticker"])
        return markets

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
        except Exception as exc:
            # A timeout or dropped connection: Kalshi may have accepted the order. Never send a second one
            # for this market; the engine stops entering it and tells the owner to look at Kalshi.
            self.db.update_order(self.tenant_id, order_id, status="unknown",
                                 note=f"no answer from Kalshi ({type(exc).__name__}); check your Kalshi orders")
            raise OrderOutcomeUnknown(market["ticker"]) from exc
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
        return self._paid(pending.exchange_order_id, pending.market["ticker"], pending.side, pending.price)

    def _paid(self, exchange_order_id, ticker, side, fallback_price):
        """(average price paid, fees) for an order, from Kalshi's own fills."""
        rows = self.client.fills(exchange_order_id, ticker)
        count = sum(_count(f) for f in rows)
        cost = sum(_count(f) * _side_price(f, side) for f in rows)
        return ((cost / count) if count else fallback_price), sum(_fee(f) for f in rows)

    def recover(self) -> list:
        """After a restart: settle the fate of buy orders the engine was still waiting on.

        A resting order is cancelled; whatever filled becomes a position; an order with no
        exchange id (Kalshi never answered) stays marked unknown. Returns the markets involved,
        so the engine does not enter them again."""
        orders = self.db.unresolved_orders(self.tenant_id, self.bot["id"], self.mode)
        for order in orders:
            self._resolve(order)
        self._cash = (0.0, None)
        return [order["market_ticker"] for order in orders]

    def _resolve(self, order):
        exchange_id = order.get("exchange_order_id")
        if not exchange_id:
            return self.db.update_order(self.tenant_id, order["id"], status="unknown",
                                        note="sent before a restart with no answer from Kalshi; check your Kalshi orders")
        filled = self._cancel_and_count(exchange_id, order["market_ticker"])
        if filled <= 0:
            return self.db.update_order(self.tenant_id, order["id"], status="canceled", note="cancelled after a restart")
        price, fee = self._paid(exchange_id, order["market_ticker"], order["side"], order["price"])
        self.db.update_order(self.tenant_id, order["id"], status="filled", filled=filled, note="found filled after a restart")
        self.db.open_position(self.tenant_id, self.bot["id"], self.mode, order["market_ticker"], order["side"],
                              filled, price, fee)

    def _cancel_and_count(self, exchange_id, ticker) -> float:
        """Cancel the order if it is still resting; return how many contracts it filled."""
        found = self.client.get_order(exchange_id)
        if str(found.get("status", "")).lower() in ("resting", "pending"):
            try:
                self.client.cancel_order(exchange_id, ticker)
            except KalshiError:
                pass
            found = self.client.get_order(exchange_id)
        return float(found.get("fill_count_fp") or found.get("fill_count") or 0)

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
        if filled <= 0:
            self.db.update_order(self.tenant_id, order_id, status="canceled", note="exit not filled; retrying")
            return None
        rows = self.client.fills(order.get("order_id"), position["market_ticker"])
        proceeds = sum(_count(f) * _side_price(f, position["side"]) for f in rows) or price * filled
        fee = sum(_fee(f) for f in rows)
        self._cash = (0.0, None)
        if filled < position["contracts"]:
            return self._part_exit(position, order_id, order.get("order_id"), filled, proceeds, fee, reason)
        pnl = proceeds - fee - position["entry_price"] * position["contracts"] - position["entry_fees"]
        self.db.update_order(self.tenant_id, order_id, status="filled", filled=filled, exchange_order_id=order.get("order_id"))
        self.db.close_position(self.tenant_id, position["id"], proceeds / filled, reason, pnl)
        return pnl

    def _part_exit(self, position, order_id, exchange_id, filled, proceeds, fee, reason):
        """Part of the position is really gone: book that part and keep the rest open, so the
        records match the account and the next try sells only what is left."""
        share = filled / position["contracts"]
        part = proceeds - fee - (position["entry_price"] * filled + position["entry_fees"] * share)
        self.db.split_position(self.tenant_id, position["id"], filled, proceeds / filled, f"{reason} (part)", part)
        self.db.update_order(self.tenant_id, order_id, status="filled", filled=filled, exchange_order_id=exchange_id,
                             note="exit partly filled; the rest is still open")
        return None

    def settle(self, position, result):
        payout = 1.0 if result == position["side"] else 0.0
        pnl = (payout - position["entry_price"]) * position["contracts"] - position["entry_fees"]
        self.db.close_position(self.tenant_id, position["id"], payout, f"settled {result}", pnl)
        self._cash = (0.0, None)
        return pnl
