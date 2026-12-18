"""Kalshi REST client: public market data, and signed calls with one tenant's key.

Signing: RSA-PSS (SHA-256, salt = digest length) over `timestamp_ms + METHOD + path`, where
path is the full API path without the query string (e.g. /trade-api/v2/portfolio/balance).

A KeyedClient holds exactly one tenant's key and is created only by the live broker for
that tenant's bots. Nothing else in the service ever sees a decrypted key.
"""
import base64
import time
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

USER_AGENT = "tickwise/0.1"


class KalshiError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(f"Kalshi {status} {code}: {message}" + (f" ({details})" if details else ""))
        self.status, self.code, self.message, self.details = status, code, message, details


def _raise_for(response):
    if response.status_code < 400:
        return
    code, message, details = "http_error", response.text[:200], None
    try:
        err = response.json().get("error") or {}
        code, message, details = err.get("code", code), err.get("message", message), err.get("details")
    except Exception:
        pass
    raise KalshiError(response.status_code, code, message, details)


class PublicClient:
    """Unauthenticated market data. Shared by every tenant (one server IP budget)."""

    def __init__(self, api_base, http=None, limiter=None):
        self.api_base = api_base.rstrip("/")
        self.http = http or httpx.Client(timeout=10, headers={"User-Agent": USER_AGENT})
        self.limiter = limiter

    def get(self, path, params=None):
        if self.limiter:
            self.limiter.acquire("public", 10)
        response = self.http.get(self.api_base + path, params=params)
        _raise_for(response)
        return response.json()

    def open_markets(self, series_ticker, limit=20):
        return self.get("/markets", {"series_ticker": series_ticker, "status": "open", "limit": limit}).get("markets", [])

    def market(self, ticker):
        return self.get(f"/markets/{ticker}").get("market", {})

    def orderbook(self, ticker):
        return self.get(f"/markets/{ticker}/orderbook").get("orderbook_fp", {})

    def exchange_status(self):
        return self.get("/exchange/status")

    def series(self, series_ticker):
        return self.get(f"/series/{series_ticker}").get("series", {})


def load_private_key(pem: str):
    try:
        return serialization.load_pem_private_key(pem.strip().encode("utf-8") + b"\n", password=None)
    except Exception as exc:
        raise ValueError("this is not a valid unencrypted PEM private key") from exc


def sign(private_key, timestamp_ms: str, method: str, path: str) -> str:
    message = f"{timestamp_ms}{method.upper()}{path}".encode("utf-8")
    signature = private_key.sign(
        message,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode("ascii")


class KeyedClient:
    """Signed calls for one tenant. Order and portfolio endpoints only."""

    def __init__(self, api_base, key_id, private_key_pem, http=None, limiter=None, limiter_key=None):
        self.api_base = api_base.rstrip("/")
        self._path_prefix = urlsplit(self.api_base).path          # /trade-api/v2
        self._key_id = key_id
        self._private_key = load_private_key(private_key_pem)
        self.http = http or httpx.Client(timeout=10, headers={"User-Agent": USER_AGENT})
        self.limiter = limiter
        self.limiter_key = limiter_key

    def __repr__(self):
        return "KeyedClient(<tenant key hidden>)"

    def _headers(self, method, path):
        timestamp = str(int(time.time() * 1000))
        return {
            "KALSHI-ACCESS-KEY": self._key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": sign(self._private_key, timestamp, method, self._path_prefix + path),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def request(self, method, path, params=None, json_body=None, bucket="read", cost=10):
        if self.limiter:
            self.limiter.acquire(f"{self.limiter_key}:{bucket}", cost)
        url = self.api_base + path + (("?" + urlencode(params)) if params else "")
        response = self.http.request(method, url, headers=self._headers(method, path), json=json_body)
        _raise_for(response)
        return response.json() if response.content else {}

    # ---- calls used by the live broker -----------------------------------------
    def balance_dollars(self) -> float:
        data = self.request("GET", "/portfolio/balance", bucket="balance", cost=1)
        return float(data.get("balance", 0)) / 100.0

    def create_order(self, *, ticker, side, action, contracts, price, client_order_id,
                     post_only=False, time_in_force="good_till_canceled", expiration_ts=None, reduce_only=False):
        """side: 'yes'/'no' (outcome), action: 'buy'/'sell', price: that outcome's price in dollars."""
        yes_price = price if side == "yes" else 1.0 - price
        if side == "yes":
            book_side = "bid" if action == "buy" else "ask"
        else:
            book_side = "ask" if action == "buy" else "bid"
        body = {
            "ticker": ticker,
            "side": book_side,
            "count": str(int(contracts)),
            "price": f"{yes_price:.4f}",
            "time_in_force": time_in_force,
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": client_order_id,
            "exchange_index": -1,
        }
        if post_only:
            body["post_only"] = True
        if reduce_only:
            body["reduce_only"] = True
        if expiration_ts is not None:
            body["expiration_time"] = int(expiration_ts)
        data = self.request("POST", "/portfolio/events/orders", json_body=body, bucket="write", cost=10)
        return data.get("order", data)

    def get_order(self, order_id):
        data = self.request("GET", f"/portfolio/orders/{order_id}")
        return data.get("order", data)

    def cancel_order(self, order_id, ticker):
        return self.request("DELETE", f"/portfolio/events/orders/{order_id}",
                            params={"market_ticker": ticker, "exchange_index": -1}, bucket="write", cost=2)

    def fills(self, order_id, ticker):
        return self.request("GET", "/portfolio/fills", params={"order_id": order_id, "ticker": ticker, "limit": 100}).get("fills", [])

    def settlements_since(self, min_ts, max_pages=20) -> list:
        """Every settlement in the account since `min_ts` (read-only), following Kalshi's pages."""
        rows, cursor = [], None
        for _ in range(max_pages):
            params = {"min_ts": int(min_ts), "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self.request("GET", "/portfolio/settlements", params=params)
            rows += data.get("settlements", [])
            cursor = data.get("cursor")
            if not cursor or not data.get("settlements"):
                break
        return rows

    def settlements(self, ticker):
        return self.request("GET", "/portfolio/settlements", params={"ticker": ticker, "limit": 50}).get("settlements", [])


class BearerClient(KeyedClient):
    """The same calls, authorised by a linked account's OAuth access token instead of a signed key.
    `session` is a kalshi_oauth.LinkedSession; it refreshes and persists tokens as needed."""

    def __init__(self, api_base, session, http=None, limiter=None, limiter_key=None):
        self.api_base = api_base.rstrip("/")
        self._path_prefix = urlsplit(self.api_base).path
        self.session = session
        self.http = http or httpx.Client(timeout=10, headers={"User-Agent": USER_AGENT})
        self.limiter = limiter
        self.limiter_key = limiter_key

    def __repr__(self):
        return "BearerClient(<linked account hidden>)"

    def _headers(self, method, path):
        return {**self.session.headers(), "Content-Type": "application/json", "Accept": "application/json"}


def best_quotes(orderbook: dict) -> dict:
    """Best bids and implied asks from an `orderbook_fp` payload (prices in dollars)."""
    def best(levels):
        prices = []
        for level in levels or []:
            try:
                price, size = float(level[0]), float(level[1])
            except (TypeError, ValueError, IndexError):
                continue
            if size > 0:
                prices.append(price)
        return max(prices) if prices else None

    yes_bid, no_bid = best(orderbook.get("yes_dollars")), best(orderbook.get("no_dollars"))
    return {
        "yes_bid": yes_bid,
        "no_bid": no_bid,
        "yes_ask": round(1.0 - no_bid, 4) if no_bid else None,
        "no_ask": round(1.0 - yes_bid, 4) if yes_bid else None,
    }
