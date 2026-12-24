"""Shared market data. Each market's order book is read once per poll for ALL tenants
(Kalshi limits public data per server IP), and each series' current market is looked up
from a cache.
"""
import threading
import time
from datetime import datetime

from .kalshi import best_quotes as kalshi_best_quotes
from .polymarket import best_quotes as polymarket_best_quotes, is_polymarket


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


class MarketData:
    def __init__(self, public_client, clock=time.time, discovery_ttl=30.0, quote_ttl=1.0, polymarket_client=None):
        self.public = public_client
        self.polymarket = polymarket_client
        self.clock = clock
        self.discovery_ttl, self.quote_ttl = discovery_ttl, quote_ttl
        self._markets = {}       # series -> (fetched_at, market dict or None)
        self._quotes = {}        # ticker -> (fetched_at, quote)
        self._results = {}       # ticker -> (fetched_at, result or None)
        self._fee_types = {}     # series -> fee type
        self._statuses = {}      # venue -> (fetched_at, active)
        self._lock = threading.Lock()
        self.status_ok_at = None  # last time Kalshi's exchange status was read successfully

    def _client_for(self, identifier):
        if is_polymarket(identifier):
            return self.polymarket
        return self.public

    def current_market(self, series_ticker):
        """The open market of the series that closes soonest (still trading), or None."""
        now = self.clock()
        with self._lock:
            cached = self._markets.get(series_ticker)
            if cached and now - cached[0] < self.discovery_ttl and cached[1] and (cached[1]["close_ts"] or 0) > now:
                return cached[1]
        client = self._client_for(series_ticker)
        if client is None:
            return None
        markets = []
        for m in client.open_markets(series_ticker):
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
        client = self._client_for(ticker)
        if client is None:
            return {}
        quote = (polymarket_best_quotes if is_polymarket(ticker) else kalshi_best_quotes)(client.orderbook(ticker))
        quote["at"] = now
        with self._lock:
            self._quotes[ticker] = (now, quote)
        return quote

    def result(self, ticker, ttl=10.0):
        """'yes' / 'no' once the venue has determined the market, else None."""
        now = self.clock()
        with self._lock:
            cached = self._results.get(ticker)
            if cached and (cached[1] or now - cached[0] < ttl):
                return cached[1]
        client = self._client_for(ticker)
        if client is None:
            return None
        market = client.market(ticker)
        result = market.get("result") if market.get("result") in ("yes", "no") else None
        with self._lock:
            self._results[ticker] = (now, result)
        return result

    def trading_active(self, ttl=30.0, series_ticker=None) -> bool:
        """False during maintenance or an outage, and when the status cannot be read."""
        venue = "polymarket" if is_polymarket(series_ticker) else "kalshi"
        now = self.clock()
        with self._lock:
            cached = self._statuses.get(venue)
            if cached and now - cached[0] < ttl:
                return cached[1]
        client = self.polymarket if venue == "polymarket" else self.public
        if client is None:
            active = False
        else:
            try:
                active = bool(client.exchange_status().get("trading_active"))
                if venue == "kalshi":
                    self.status_ok_at = now
            except Exception:
                active = False
        with self._lock:
            self._statuses[venue] = (now, active)
        return active

    def fee_type(self, series_ticker):
        with self._lock:
            if series_ticker in self._fee_types:
                return self._fee_types[series_ticker]
        poly = is_polymarket(series_ticker)
        client = self._client_for(series_ticker)
        try:
            default = "polymarket_005" if poly else "quadratic"
            fee_type = (client.series(series_ticker).get("fee_type") if client else None) or default
        except Exception:
            fee_type = "polymarket_005" if poly else "quadratic_with_maker_fees"   # conservative fallback
        with self._lock:
            self._fee_types[series_ticker] = fee_type
        return fee_type
