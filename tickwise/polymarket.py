"""Read-only Polymarket adapter: Gamma API catalog + CLOB public order books.

No wallets, no private keys, no order submission. Used strictly for market discovery,
live order-book quotes, fee-category lookup, and settlement detection in paper mode.

Series and market identifiers are prefixed with `POLY:` (e.g. `POLY:btc-up-or-down-15m`),
allowing Kalshi and Polymarket bots to share one engine, feed cache, and ledger without
schema changes.
"""
import json
import re
import threading

import httpx

USER_AGENT = "tickwise/0.2"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"

POLY_PREFIX = "POLY:"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,95}$")

# 2026 Polymarket taker fee coefficients by market category (makers pay 0%).
_LOW_FEE_HINTS = ("economics", "economy", "macro", "fed", "weather", "climate", "culture", "mentions")
_FREE_HINTS = ("geopolitics", "world")
_HIGH_FEE_HINTS = ("5m", "15m", "updown", "sports", "finance", "tech", "election", "politics", "nba", "nfl", "mlb")


def is_polymarket(identifier) -> bool:
    return isinstance(identifier, str) and identifier.upper().startswith(POLY_PREFIX)


def normalize_ticker(raw: str) -> str:
    """Normalize a Kalshi ticker (`KXBTC15M`) or Polymarket slug (`POLY:btc-up-or-down-15m`)."""
    text = str(raw or "").strip()
    if text.upper().startswith(POLY_PREFIX):
        slug = text[len(POLY_PREFIX):].strip().lower()
        return f"{POLY_PREFIX}{slug}"
    return text.upper()


def valid_ticker(raw: str) -> bool:
    text = normalize_ticker(raw)
    if is_polymarket(text):
        slug = text[len(POLY_PREFIX):]
        return bool(_SLUG_RE.fullmatch(slug))
    return bool(text) and len(text) <= 40 and text.replace("-", "").replace("_", "").isalnum()


def strip_prefix(identifier: str) -> str:
    text = str(identifier or "").strip()
    return text[len(POLY_PREFIX):].strip().lower() if is_polymarket(text) else text.lower()


def _parse_json_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []
    return []


def _binary_tokens(market: dict):
    """Return (yes_token_id, no_token_id) for a 2-outcome market, else None."""
    tokens = _parse_json_list(market.get("clobTokenIds"))
    if len(tokens) != 2:
        return None
    outcomes = [str(o).strip().lower() for o in _parse_json_list(market.get("outcomes"))]
    t0, t1 = str(tokens[0]).strip(), str(tokens[1]).strip()
    if not t0 or not t1:
        return None
    if len(outcomes) == 2 and outcomes[0] == "no" and outcomes[1] == "yes":
        return (t1, t0)
    return (t0, t1)


def _settlement_result(market: dict):
    """Return 'yes' or 'no' once Polymarket reports the market closed with a clear winner."""
    if not market or not market.get("closed"):
        return None
    prices = _parse_json_list(market.get("outcomePrices"))
    if len(prices) != 2:
        return None
    try:
        p0, p1 = float(prices[0]), float(prices[1])
    except (TypeError, ValueError):
        return None
    outcomes = [str(o).strip().lower() for o in _parse_json_list(market.get("outcomes"))]
    if len(outcomes) == 2 and outcomes[0] == "no" and outcomes[1] == "yes":
        p0, p1 = p1, p0
    if p0 >= 0.99 and p1 <= 0.01:
        return "yes"
    if p1 >= 0.99 and p0 <= 0.01:
        return "no"
    return None


def infer_fee_type(slug: str, category: str = "", tags: list = None) -> str:
    """Map Polymarket market metadata to Tickwise's fee_type code."""
    blob = " ".join([str(slug or ""), str(category or ""), *(str(t) for t in (tags or []))]).lower()
    if any(h in blob for h in _HIGH_FEE_HINTS):
        return "polymarket_005"
    if any(h in blob for h in _FREE_HINTS):
        return "polymarket_free"
    if any(h in blob for h in _LOW_FEE_HINTS):
        return "polymarket_001"
    return "polymarket_005"   # conservative default when category is unknown


def best_quotes(orderbook: dict) -> dict:
    """Best YES/NO bids and asks from a Polymarket CLOB `/book` payload.

    Explicitly computes max(bids) and min(asks) because CLOB arrays are not guaranteed
    to be sorted across all endpoints. NO quotes follow binary complementarity (YES + NO = $1).
    """
    def prices_of(levels):
        out = []
        for level in levels or []:
            try:
                if isinstance(level, dict):
                    price, size = float(level.get("price")), float(level.get("size"))
                else:
                    price, size = float(level[0]), float(level[1])
            except (TypeError, ValueError, IndexError):
                continue
            if size > 0 and 0.0 < price < 1.0:
                out.append(price)
        return out

    bids = prices_of(orderbook.get("bids"))
    asks = prices_of(orderbook.get("asks"))
    yes_bid = max(bids) if bids else None
    yes_ask = min(asks) if asks else None
    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": round(1.0 - yes_ask, 4) if yes_ask is not None else None,
        "no_ask": round(1.0 - yes_bid, 4) if yes_bid is not None else None,
    }


class PolymarketError(Exception):
    def __init__(self, status, message):
        super().__init__(f"Polymarket {status}: {message}")
        self.status, self.message = status, message


class PolymarketPublicClient:
    """Unauthenticated read-only client for Polymarket Gamma + CLOB public endpoints."""

    def __init__(self, gamma_base=GAMMA_API_BASE, clob_base=CLOB_API_BASE, http=None, limiter=None):
        self.gamma_base = gamma_base.rstrip("/")
        self.clob_base = clob_base.rstrip("/")
        self.http = http or httpx.Client(timeout=10, headers={"User-Agent": USER_AGENT})
        self.limiter = limiter
        self._lock = threading.Lock()
        self._tokens = {}       # market_slug -> (yes_token_id, no_token_id)
        self._fee_types = {}    # series_slug -> fee_type

    def _get(self, base, path, params=None):
        if self.limiter:
            self.limiter.acquire("public", 5)
        response = self.http.get(base + path, params=params)
        if response.status_code >= 400:
            raise PolymarketError(response.status_code, response.text[:200])
        return response.json()

    def _cache_market(self, raw: dict, series_slug: str = None):
        slug = str(raw.get("slug") or "").strip().lower()
        tokens = _binary_tokens(raw)
        if slug and tokens:
            with self._lock:
                self._tokens[slug] = tokens
        if series_slug:
            tags = [t.get("slug") or t.get("label") or "" for t in (raw.get("tags") or []) if isinstance(t, dict)]
            fee_type = infer_fee_type(series_slug + " " + slug, raw.get("category") or "", tags)
            with self._lock:
                self._fee_types[series_slug] = fee_type

    def _normalize_open(self, raw_markets: list, series_slug: str) -> list:
        out = []
        for raw in raw_markets or []:
            if not isinstance(raw, dict):
                continue
            if raw.get("closed") or raw.get("active") is False or raw.get("enableOrderBook") is False:
                continue
            slug = str(raw.get("slug") or "").strip().lower()
            tokens = _binary_tokens(raw)
            if not slug or not tokens:
                continue
            self._cache_market(raw, series_slug=series_slug)
            out.append({
                "ticker": f"{POLY_PREFIX}{slug}",
                "close_time": raw.get("endDate") or raw.get("end_date_iso"),
                "open_time": raw.get("startDate") or raw.get("start_date_iso") or raw.get("createdAt"),
                "title": raw.get("question") or raw.get("title") or slug,
                "yes_token_id": tokens[0],
                "no_token_id": tokens[1],
            })
        return out

    def open_markets(self, series_ticker: str, limit: int = 20) -> list:
        """Discover open binary markets by Polymarket series slug, event slug, or market slug."""
        slug = strip_prefix(series_ticker)
        if not slug:
            return []

        # 1. Recurring series (e.g. btc-up-or-down-15m): look up series -> active events -> markets.
        series_slug = {
            "btc-updown-15m": "btc-up-or-down-15m",
            "btc-updown-5m": "btc-up-or-down-5m",
            "btc-updown-hourly": "btc-up-or-down-hourly",
            "btc-updown-daily": "btc-up-or-down-daily",
        }.get(slug, slug)
        try:
            series_rows = self._get(self.gamma_base, "/series", {"slug": series_slug})
        except PolymarketError:
            series_rows = []
        if isinstance(series_rows, dict):
            series_rows = [series_rows]
        if isinstance(series_rows, list) and series_rows:
            series_id = series_rows[0].get("id")
            events = series_rows[0].get("events") or []
            if series_id and not any(isinstance(e, dict) and e.get("markets") for e in events):
                events = self._get(self.gamma_base, "/events", {
                    "series_id": series_id, "active": "true", "closed": "false", "limit": limit,
                })
            markets = []
            for ev in events or []:
                if isinstance(ev, dict):
                    markets.extend(ev.get("markets") or [])
            found = self._normalize_open(markets, slug)
            if found:
                return found

        # 2. Event slug (e.g. polymarket.com/event/<slug>).
        try:
            events = self._get(self.gamma_base, "/events", {"slug": slug, "active": "true", "closed": "false"})
        except PolymarketError:
            events = []
        if isinstance(events, list) and events:
            markets = []
            for ev in events:
                if isinstance(ev, dict):
                    markets.extend(ev.get("markets") or [])
            found = self._normalize_open(markets, slug)
            if found:
                return found

        # 3. Direct market slug (e.g. single binary question).
        try:
            rows = self._get(self.gamma_base, "/markets", {"slug": slug})
        except PolymarketError:
            rows = []
        if isinstance(rows, dict):
            rows = [rows]
        return self._normalize_open(rows if isinstance(rows, list) else [], slug)

    def _raw_market(self, ticker: str) -> dict:
        slug = strip_prefix(ticker)
        if not slug:
            return {}
        data = self._get(self.gamma_base, f"/markets/slug/{slug}")
        if isinstance(data, dict):
            self._cache_market(data)
            return data
        return {}

    def market(self, ticker: str) -> dict:
        raw = self._raw_market(ticker)
        return {
            "ticker": f"{POLY_PREFIX}{strip_prefix(ticker)}",
            "result": _settlement_result(raw),
            "closed": bool(raw.get("closed")),
            "title": raw.get("question") or raw.get("title") or "",
        }

    def _yes_token(self, ticker: str):
        slug = strip_prefix(ticker)
        with self._lock:
            cached = self._tokens.get(slug)
        if cached:
            return cached[0]
        raw = self._raw_market(ticker)
        tokens = _binary_tokens(raw)
        return tokens[0] if tokens else None

    def orderbook(self, ticker: str) -> dict:
        yes_token = self._yes_token(ticker)
        if not yes_token:
            return {}
        return self._get(self.clob_base, "/book", {"token_id": yes_token})

    def quotes(self, ticker: str) -> dict:
        return best_quotes(self.orderbook(ticker))

    def exchange_status(self) -> dict:
        """Check Polymarket CLOB availability (24/7 unless unreachable)."""
        data = self._get(self.clob_base, "/ok")
        ok = data == "OK" or (isinstance(data, dict) and str(data.get("status", "")).upper() in ("OK", "TRUE")) or bool(data)
        return {"trading_active": ok}

    def series(self, series_ticker: str) -> dict:
        slug = strip_prefix(series_ticker)
        with self._lock:
            cached = self._fee_types.get(slug)
        if cached:
            return {"fee_type": cached}
        return {"fee_type": infer_fee_type(slug)}
