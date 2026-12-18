"""Kalshi account linking with OAuth 2.0 (Authorization Code + PKCE S256).

Self-host edition only: the hosted service stays paper-only and never holds a Kalshi credential.
Pure logic, no web wiring: the HTTP client is injected, so it is fully testable offline.

Per Kalshi's "Account Linking and Trading" doc (Nov 2026):
  - scopes: read::portfolio and write::trade
  - access tokens last 20 minutes; every refresh returns a NEW refresh token that replaces the old
    one, so the new one must be stored each time (reusing a replaced token ends the link)
  - a link left unrefreshed for 48 hours lapses and the user must link again
  - the authorize, token and revoke URLs and the client ID come from Kalshi per environment
    (demo first); they are configuration, never hard-coded here.
"""
import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode

SCOPES = "read::portfolio write::trade"
ACCESS_SKEW = 60                   # refresh a minute before the 20-minute access token expires
LINK_LAPSE_SECONDS = 48 * 3600     # an unrefreshed link lapses after 48 hours


class OAuthError(Exception):
    pass


class LinkLapsed(OAuthError):
    """The refresh token is no longer usable; the user has to link again."""


def new_verifier() -> str:
    return secrets.token_urlsafe(64)             # 86 chars, within RFC 7636's 43 to 128


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class OAuthConfig:
    def __init__(self, client_id, authorize_url, token_url, revoke_url, redirect_uri, client_secret="", api_base=""):
        for name, value in (("client_id", client_id), ("authorize_url", authorize_url),
                            ("token_url", token_url), ("revoke_url", revoke_url), ("redirect_uri", redirect_uri)):
            if not value:
                raise ValueError(f"Kalshi OAuth {name} is not set")
        self.client_id, self.client_secret = client_id, client_secret
        self.authorize_url, self.token_url, self.revoke_url = authorize_url, token_url, revoke_url
        self.redirect_uri, self.api_base = redirect_uri, api_base

    @classmethod
    def from_env(cls, env, redirect_uri):
        return cls(env.get("KALSHI_OAUTH_CLIENT_ID", ""), env.get("KALSHI_OAUTH_AUTHORIZE_URL", ""),
                   env.get("KALSHI_OAUTH_TOKEN_URL", ""), env.get("KALSHI_OAUTH_REVOKE_URL", ""),
                   redirect_uri, env.get("KALSHI_OAUTH_CLIENT_SECRET", ""), env.get("KALSHI_OAUTH_API_BASE", ""))


class KalshiOAuth:
    def __init__(self, config: OAuthConfig, http, clock=time.time):
        self.c, self.http, self.clock = config, http, clock

    def start(self, state: str):
        """Returns (url to send the user to, code_verifier to keep until the callback)."""
        verifier = new_verifier()
        query = urlencode({"response_type": "code", "client_id": self.c.client_id, "redirect_uri": self.c.redirect_uri,
                           "scope": SCOPES, "state": state, "code_challenge": challenge_for(verifier),
                           "code_challenge_method": "S256"})
        return f"{self.c.authorize_url}?{query}", verifier

    def _post(self, url, data):
        data = {**data, "client_id": self.c.client_id}
        if self.c.client_secret:                  # hosted-style server apps; self-host uses PKCE alone
            data["client_secret"] = self.c.client_secret
        response = self.http.post(url, data=data)
        body = response.json() if response.status_code == 200 else {}
        return response.status_code, body

    def _tokens(self, body):
        if not body.get("access_token") or not body.get("refresh_token"):
            raise OAuthError("Kalshi did not return both tokens")
        now = self.clock()
        return {"access_token": body["access_token"], "refresh_token": body["refresh_token"],
                "access_expires_at": now + float(body.get("expires_in") or 1200), "refreshed_at": now}

    def exchange(self, code: str, verifier: str) -> dict:
        status, body = self._post(self.c.token_url, {"grant_type": "authorization_code", "code": code,
                                                     "redirect_uri": self.c.redirect_uri, "code_verifier": verifier})
        if status != 200:
            raise OAuthError(f"Kalshi refused the authorization code (HTTP {status})")
        return self._tokens(body)

    def refresh(self, tokens: dict) -> dict:
        """Trade the refresh token for a new pair. The caller MUST persist the returned dict
        before using it: the old refresh token is now dead."""
        if self.clock() - float(tokens.get("refreshed_at") or 0) > LINK_LAPSE_SECONDS:
            raise LinkLapsed("unrefreshed for more than 48 hours; link the account again")
        status, body = self._post(self.c.token_url, {"grant_type": "refresh_token",
                                                     "refresh_token": tokens["refresh_token"]})
        if status in (400, 401):
            raise LinkLapsed("Kalshi no longer accepts this link; link the account again")
        if status != 200:
            raise OAuthError(f"Kalshi token refresh failed (HTTP {status})")
        return self._tokens(body)

    def revoke(self, tokens: dict) -> bool:
        status, _ = self._post(self.c.revoke_url, {"token": tokens["refresh_token"], "token_type_hint": "refresh_token"})
        return status == 200


class LinkedSession:
    """Holds one user's tokens and hands out a fresh access token, persisting every rotation."""

    def __init__(self, oauth: KalshiOAuth, tokens: dict, save):
        self.oauth, self.tokens, self.save = oauth, dict(tokens), save

    def access_token(self) -> str:
        if self.oauth.clock() >= self.tokens["access_expires_at"] - ACCESS_SKEW:
            fresh = self.oauth.refresh(self.tokens)
            self.save(fresh)                      # persist BEFORE use: the old refresh token is dead
            self.tokens = fresh
        return self.tokens["access_token"]

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.access_token()}"}


# ---- glue to the database and settings (self-host only) -------------------------------------
import json


def redirect_uri(settings) -> str:
    return settings.public_url.rstrip('/') + '/kalshi/oauth/callback'


def make_oauth(settings, http, clock=time.time) -> KalshiOAuth:
    return KalshiOAuth(OAuthConfig(settings.kalshi_oauth_client_id, settings.kalshi_oauth_authorize_url,
                                   settings.kalshi_oauth_token_url, settings.kalshi_oauth_revoke_url,
                                   redirect_uri(settings), settings.kalshi_oauth_client_secret), http, clock)


def store_tokens(db, box, tenant_id, tokens, actor=None):
    db.save_oauth_link(tenant_id, box.seal(json.dumps(tokens)), tokens['refreshed_at'], actor)


def linked_session(db, box, oauth, tenant_id):
    """A LinkedSession for the tenant's stored link, or None. Every rotation is written back sealed."""
    row = db.oauth_link(tenant_id)
    if not row:
        return None
    tokens = json.loads(box.open(row['tokens_sealed']))
    return LinkedSession(oauth, tokens, lambda fresh: store_tokens(db, box, tenant_id, fresh))
