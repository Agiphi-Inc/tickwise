import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tickwise.kalshi_oauth import (LINK_LAPSE_SECONDS, KalshiOAuth, LinkedSession, LinkLapsed, OAuthConfig,
                                   OAuthError, challenge_for, new_verifier)


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def post(self, url, data=None):
        self.calls.append((url, dict(data)))
        return self.responses.pop(0)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def cfg(secret=""):
    return OAuthConfig("cid", "https://k.test/authorize", "https://k.test/token", "https://k.test/revoke",
                       "http://localhost:8000/kalshi/oauth/callback", client_secret=secret)


def pair(n, expires=1200):
    return FakeResponse(200, {"access_token": f"a{n}", "refresh_token": f"r{n}", "expires_in": expires})


class KalshiOAuthTests(unittest.TestCase):
    def test_pkce_s256_matches_rfc7636_vector(self):
        self.assertEqual(challenge_for("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
        self.assertGreaterEqual(len(new_verifier()), 43)

    def test_authorize_url_has_scopes_state_and_challenge(self):
        oauth = KalshiOAuth(cfg(), FakeHttp())
        url, verifier = oauth.start("st8")
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.assertEqual(q["scope"], "read::portfolio write::trade")
        self.assertEqual((q["state"], q["code_challenge_method"]), ("st8", "S256"))
        self.assertEqual(q["code_challenge"], challenge_for(verifier))
        self.assertNotIn("client_secret", q)

    def test_exchange_sends_verifier_and_returns_tokens(self):
        http, clock = FakeHttp(pair(1)), Clock()
        tokens = KalshiOAuth(cfg(), http, clock).exchange("code", "ver")
        self.assertEqual(http.calls[0][1]["code_verifier"], "ver")
        self.assertNotIn("client_secret", http.calls[0][1])
        self.assertEqual((tokens["access_token"], tokens["access_expires_at"]), ("a1", 2200.0))

    def test_server_app_sends_client_secret(self):
        http = FakeHttp(pair(1))
        KalshiOAuth(cfg("shh"), http, Clock()).exchange("code", "ver")
        self.assertEqual(http.calls[0][1]["client_secret"], "shh")

    def test_rejected_code_raises(self):
        with self.assertRaises(OAuthError):
            KalshiOAuth(cfg(), FakeHttp(FakeResponse(400, {})), Clock()).exchange("bad", "v")

    def test_refresh_rotates_and_is_saved_before_use(self):
        clock, saved = Clock(), []
        oauth = KalshiOAuth(cfg(), FakeHttp(pair(1), pair(2)), clock)
        session = LinkedSession(oauth, oauth.exchange("c", "v"), saved.append)
        self.assertEqual(session.access_token(), "a1")
        self.assertEqual(saved, [])                      # still fresh, no refresh
        clock.t += 1200 - 30                             # inside the one-minute skew
        self.assertEqual(session.access_token(), "a2")
        self.assertEqual(saved[0]["refresh_token"], "r2")
        self.assertEqual(oauth.http.calls[1][1]["refresh_token"], "r1")
        self.assertEqual(session.headers(), {"Authorization": "Bearer a2"})

    def test_link_lapses_after_48_hours_without_calling_kalshi(self):
        clock = Clock()
        http = FakeHttp(pair(1))
        oauth = KalshiOAuth(cfg(), http, clock)
        tokens = oauth.exchange("c", "v")
        clock.t += LINK_LAPSE_SECONDS + 1
        with self.assertRaises(LinkLapsed):
            oauth.refresh(tokens)
        self.assertEqual(len(http.calls), 1)

    def test_reused_refresh_token_is_a_lapsed_link(self):
        oauth = KalshiOAuth(cfg(), FakeHttp(pair(1), FakeResponse(400, {"error": "invalid_grant"})), Clock())
        with self.assertRaises(LinkLapsed):
            oauth.refresh(oauth.exchange("c", "v"))

    def test_revoke(self):
        http = FakeHttp(pair(1), FakeResponse(200, {}))
        oauth = KalshiOAuth(cfg(), http, Clock())
        self.assertTrue(oauth.revoke(oauth.exchange("c", "v")))
        self.assertEqual(http.calls[1][0], "https://k.test/revoke")

    def test_config_requires_kalshi_supplied_values(self):
        with self.assertRaises(ValueError):
            OAuthConfig("", "a", "t", "r", "http://x")


if __name__ == "__main__":
    unittest.main()
