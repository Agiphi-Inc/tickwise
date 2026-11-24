"""Shared market data. Each market's order book is read once per poll for ALL tenants
(Kalshi limits public data per server IP), and each series' current market is looked up
from a cache.
"""
import threading
import time
from datetime import datetime

from .kalshi import best_quotes


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


class MarketData:
    def __init__(self, public_client, clock=time.time, discovery_ttl=30.0, quote_ttl=1.0):
        self.public = public_client
        self.clock = clock
        self.discovery_ttl, self.quote_ttl = discovery_ttl, quote_ttl
        self._markets = {}       # series -> (fetched_at, market dict or None)
        self._quotes = {}        # ticker -> (fetched_at, quote)
        self._results = {}       # ticker -> (fetched_at, result or None)
        self._fee_types = {}     # series -> fee type
        self._lock = threading.Lock()
        self.status_ok_at = None  # last time Kalshi's exchange status was read successfully

    def current_market(self, series_ticker):
        """The open market of the series that closes soonest (still trading), or None."""
        now = self.clock()
        with self._lock:
            cached = self._markets.get(series_ticker)
            if cached and now - cached[0] < self.discovery_ttl and cached[1] and (cached[1]["close_ts"] or 0) > now:
                return cached[1]
        markets = []
        for m in self.public.open_markets(series_ticker):
            close_ts, open_ts = parse_time(m.get("close_time")), parse_time(m.get("open_time"))
            if close_ts and close_ts > now and (open_ts is None or open_ts <= now):
                markets.append({"ticker": m["ticker"], "close_ts": close_ts, "open_ts": open_ts,
                                "title": m.get("title", "")})
        market = min(markets, key=lambda m: m["close_ts"]) if markets else None
        with self._lock:
            self._markets[series_ticker] = (now, market)
        return market

    def quote(self, ticker):
        now = self.clock()
        with self._lock:
            cached = self._quotes.get(ticker)
            if cached and now - cached[0] < self.quote_ttl:
                return cached[1]
        quote = best_quotes(self.public.orderbook(ticker))
        quote["at"] = now
        with self._lock:
            self._quotes[ticker] = (now, quote)
        return quote

    def result(self, ticker, ttl=10.0):
        """'yes' / 'no' once Kalshi has determined the market, else None."""
        now = self.clock()
        with self._lock:
            cached = self._results.get(ticker)
            if cached and (cached[1] or now - cached[0] < ttl):
                return cached[1]
        market = self.public.market(ticker)
        result = market.get("result") if market.get("result") in ("yes", "no") else None
        with self._lock:
            self._results[ticker] = (now, result)
        return result

    def trading_active(self, ttl=30.0) -> bool:
        """False during Kalshi maintenance or an outage, and when the status cannot be read."""
        now = self.clock()
        with self._lock:
            cached = getattr(self, "_status", None)
            if cached and now - cached[0] < ttl:
                return cached[1]
        try:
            active = bool(self.public.exchange_status().get("trading_active"))
            self.status_ok_at = now
        except Exception:
            active = False
        with self._lock:
            self._status = (now, active)
        return active

    def fee_type(self, series_ticker):
        with self._lock:
            if series_ticker in self._fee_types:
                return self._fee_types[series_ticker]
        try:
            fee_type = self.public.series(series_ticker).get("fee_type") or "quadratic"
        except Exception:
            fee_type = "quadratic_with_maker_fees"   # unknown: assume makers pay (conservative)
        with self._lock:
            self._fee_types[series_ticker] = fee_type
        return fee_type
