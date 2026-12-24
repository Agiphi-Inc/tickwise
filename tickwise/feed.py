"""Market data shared between processes.

With one engine process per workspace, each process must not poll Kalshi by itself: Kalshi
limits public market data per server address. One *feed* process reads Kalshi for every
series that has a running bot and every market with an open position, and writes what it
reads to a small SQLite file. The workspace processes read that file and never call
Kalshi's public API.

Readers fail closed: a quote, a market or the exchange status that is too old is treated as
missing, so a stalled feed stops new entries instead of trading on old prices.
"""
import json
import sqlite3
import time

from .polymarket import is_polymarket

QUOTE_MAX_AGE = 5.0        # seconds; older quotes count as "no price"
MARKET_MAX_AGE = 120.0     # a series' current market is rediscovered every 30 s by the feed
STATUS_MAX_AGE = 90.0      # exchange status is re-read every 30 s by the feed
UNKNOWN_FEE = "quadratic_with_maker_fees"   # conservative: assume makers pay


class FeedStore:
    """Key/value snapshots with the time each was written."""

    def __init__(self, path):
        self.path = str(path)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS snap (kind TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, "
                         "value TEXT NOT NULL, PRIMARY KEY (kind, key))")

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.execute("PRAGMA synchronous=OFF")      # a cache: nothing here needs to survive a crash
        return conn

    def put(self, kind, key, value, at):
        with self._connect() as conn:
            conn.execute("INSERT INTO snap (kind, key, at, value) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT(kind, key) DO UPDATE SET at = excluded.at, value = excluded.value",
                         (kind, key, float(at), json.dumps(value)))

    def get(self, kind, key):
        """(written_at, value) or None."""
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT at, value FROM snap WHERE kind = ? AND key = ?", (kind, key)).fetchone()
        except sqlite3.Error:
            return None
        return (row[0], json.loads(row[1])) if row else None

    def prune(self, older_than):
        """Drop quotes and markets nobody has refreshed; results and fee types are kept."""
        with self._connect() as conn:
            conn.execute("DELETE FROM snap WHERE kind IN ('quote', 'market') AND at < ?", (float(older_than),))


class Feed:
    """Reads Kalshi through `md` for everything `db` says is being watched, into `store`."""

    def __init__(self, md, db, store, clock=time.time):
        self.md, self.db, self.store, self.clock = md, db, store, clock
        self.errors = 0

    def _try(self, work):
        try:
            return work()
        except Exception:
            self.errors += 1
            return None

    def step(self):
        now = self.clock()
        series, tickers = self.db.watched_markets()
        active = self._try(self.md.trading_active)
        self.store.put("status", "exchange", {"active": bool(active), "ok_at": getattr(self.md, "status_ok_at", None)}, now)
        if any(is_polymarket(name) for name in series):
            poly_active = self._try(lambda: self.md.trading_active(series_ticker="POLY:status"))
            self.store.put("status", "polymarket", {"active": bool(poly_active)}, now)
        for name in sorted(series):
            market = self._try(lambda: self.md.current_market(name))
            self.store.put("market", name, market, now)
            if market:
                quote = self._try(lambda: self.md.quote(market["ticker"]))
                if quote is not None:
                    self.store.put("quote", market["ticker"], quote, now)
            if self.store.get("fee", name) is None:
                self.store.put("fee", name, self.md.fee_type(name), now)
        for ticker in sorted(tickers):
            known = self.store.get("result", ticker)
            if known and known[1]:
                continue                              # a determined result never changes
            result = self._try(lambda: self.md.result(ticker))
            self.store.put("result", ticker, result, now)
        return len(series), len(tickers)


class SharedMarketData:
    """The MarketData interface for a workspace process: reads the feed's file only."""

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock

    def _fresh(self, kind, key, max_age):
        row = self.store.get(kind, key)
        if row is None or self.clock() - row[0] > max_age:
            return None
        return row[1]

    def current_market(self, series_ticker):
        market = self._fresh("market", series_ticker, MARKET_MAX_AGE)
        return market if market and (market.get("close_ts") or 0) > self.clock() else None

    def quote(self, ticker):
        return self._fresh("quote", ticker, QUOTE_MAX_AGE) or {}

    def result(self, ticker):
        row = self.store.get("result", ticker)
        return row[1] if row else None

    def fee_type(self, series_ticker):
        row = self.store.get("fee", series_ticker)
        if row and row[1]:
            return row[1]
        return "polymarket_005" if is_polymarket(series_ticker) else UNKNOWN_FEE

    def trading_active(self, series_ticker=None) -> bool:
        key = "polymarket" if is_polymarket(series_ticker) else "exchange"
        status = self._fresh("status", key, STATUS_MAX_AGE)
        return bool(status and status.get("active"))

    @property
    def status_ok_at(self):
        row = self.store.get("status", "exchange")
        return row[1].get("ok_at") if row else None
