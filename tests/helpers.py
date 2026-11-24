"""Shared fixtures: settings in a temp dir, fake Kalshi market data, an RSA key."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import importlib.util
import unittest

from tickwise.config import load_settings
from tickwise.crypto import SecretBox


# The hosted service's site, Slack app and email sign-in are not part of the open-source edition.
HOSTED_PACKAGE = importlib.util.find_spec("tickwise.hosted") is not None
needs_hosted = unittest.skipUnless(HOSTED_PACKAGE, "needs tickwise.hosted (not in the self-host edition)")

OWNER_PASSWORD = "correct horse battery"
_HASH = {}


def owner_hash():
    if "h" not in _HASH:
        from tickwise.auth import hash_password
        _HASH["h"] = hash_password(OWNER_PASSWORD)
    return _HASH["h"]


def settings(live=False, mode=None, **extra):
    """Hosted by default. live=True implies a self-hosted install (hosted never trades)."""
    mode = mode or ("selfhost" if live else "hosted")
    tmp = Path(tempfile.mkdtemp())
    env = {"TICKWISE_DATA_DIR": str(tmp), "TICKWISE_SESSION_SECRET": "test-session-secret",
           "TICKWISE_MASTER_KEY": SecretBox.new_key(), "SLACK_SIGNING_SECRET": "test-signing",
           "SLACK_CLIENT_ID": "cid", "SLACK_CLIENT_SECRET": "csecret",
           "TICKWISE_LIVE_TRADING_ENABLED": "true" if live else "false", "TICKWISE_PUBLIC_URL": "https://tickwise.test",
           "TICKWISE_MODE": mode}
    if mode == "selfhost":
        env["TICKWISE_ADMIN_PASSWORD_HASH"] = owner_hash()
    env.update(extra)
    return load_settings(env)


def rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return key, pem


class FakeMarketData:
    """Stands in for MarketData: the test sets the market, quote, result and fee type."""

    def __init__(self, now=1_000_000.0):
        self.now = now
        self.market = {"ticker": "KXTEST-1", "open_ts": now - 200, "close_ts": now + 700, "title": "test"}
        self.quotes = {}
        self.results = {}
        self.fee = "quadratic"

    def current_market(self, series):
        return self.market

    def quote(self, ticker):
        return dict(self.quotes.get(ticker, {}))

    def result(self, ticker):
        return self.results.get(ticker)

    def fee_type(self, series):
        return self.fee

    active = True

    def trading_active(self):
        return self.active


def quote(yes_bid, yes_ask):
    return {"yes_bid": yes_bid, "yes_ask": yes_ask, "no_bid": round(1 - yes_ask, 4), "no_ask": round(1 - yes_bid, 4)}
