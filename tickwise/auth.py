"""Dashboard sign-in, Slack request verification and CSRF tokens.

Sign-in: a user types `/tickwise dashboard` in their Slack workspace and receives a
private, single-use link valid for 10 minutes. Opening it starts a 12-hour session for that
workspace's tenant. There are no passwords to leak and no tenant can be chosen by URL.

Self-hosted: one owner signs in with a password. Only its scrypt hash is stored, and
repeated failures from one address are slowed down (PasswordGate).
"""
import base64
import hashlib
import hmac
import secrets
import time

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

LOGIN_MAX_AGE = 600
SESSION_MAX_AGE = 12 * 3600
SLACK_MAX_SKEW = 300
EMAIL_MAX_AGE = 15 * 60


class Signer:
    def __init__(self, secret: str):
        if not secret:
            raise ValueError("TICKWISE_SESSION_SECRET is not set")
        self._login = URLSafeTimedSerializer(secret, salt="tickwise-login")
        self._session = URLSafeTimedSerializer(secret, salt="tickwise-session")
        self._state = URLSafeTimedSerializer(secret, salt="tickwise-oauth-state")
        self._email = URLSafeTimedSerializer(secret, salt="tickwise-email-signin")
        self._csrf_key = hashlib.sha256(("csrf:" + secret).encode()).digest()
        self._used_logins = {}

    # single-use sign-in links ---------------------------------------------------
    def login_token(self, tenant_id, slack_user_id) -> str:
        return self._login.dumps({"t": tenant_id, "u": slack_user_id, "n": secrets.token_urlsafe(12)})

    def redeem_login(self, token):
        try:
            data = self._login.loads(token, max_age=LOGIN_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None
        now = time.time()
        self._used_logins = {n: t for n, t in self._used_logins.items() if now - t < LOGIN_MAX_AGE}
        if data["n"] in self._used_logins:
            return None
        self._used_logins[data["n"]] = now
        return data

    # email sign-in links (single use is enforced by the caller through the database) --------
    def email_token(self, email: str) -> str:
        return self._email.dumps({"e": email, "n": secrets.token_urlsafe(16)})

    def read_email_token(self, token, max_age=EMAIL_MAX_AGE):
        try:
            data = self._email.loads(token, max_age=max_age)
        except (BadSignature, SignatureExpired):
            return None
        return data if isinstance(data, dict) and data.get("e") and data.get("n") else None

    # sessions ---------------------------------------------------------------------
    def session_cookie(self, tenant_id, slack_user_id) -> str:
        return self._session.dumps({"t": tenant_id, "u": slack_user_id})

    def read_session(self, cookie):
        if not cookie:
            return None
        try:
            return self._session.loads(cookie, max_age=SESSION_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None

    def csrf_token(self, cookie) -> str:
        return hmac.new(self._csrf_key, str(cookie).encode(), hashlib.sha256).hexdigest()

    def csrf_ok(self, cookie, token) -> bool:
        return bool(cookie) and hmac.compare_digest(self.csrf_token(cookie), str(token or ""))

    # Slack OAuth state ----------------------------------------------------------------
    def oauth_state(self) -> str:
        return self._state.dumps(secrets.token_urlsafe(12))

    def oauth_state_ok(self, state) -> bool:
        try:
            self._state.loads(state, max_age=LOGIN_MAX_AGE)
            return True
        except (BadSignature, SignatureExpired):
            return False


def slack_request_ok(signing_secret, timestamp, body: bytes, signature, now=None) -> bool:
    """Slack's v0 request signature check, with a 5-minute replay window."""
    if not signing_secret or not timestamp or not signature:
        return False
    try:
        if abs((time.time() if now is None else now) - int(timestamp)) > SLACK_MAX_SKEW:
            return False
    except ValueError:
        return False
    base = b"v0:" + str(timestamp).encode() + b":" + body
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature))


# ---- self-host password sign-in ---------------------------------------------------
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MIN_PASSWORD_LENGTH = 12


def hash_password(password: str) -> str:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise ValueError(f"use at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024)
    b64 = lambda b: base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = str(stored).split("$")
        if scheme != "scrypt":
            return False
        unb64 = lambda t: base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))
        expected = unb64(digest)
        actual = hashlib.scrypt(str(password or "").encode("utf-8"), salt=unb64(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=64 * 1024 * 1024, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


class PasswordGate:
    """Per-address failure counter: after FREE_TRIES failures, each try must wait longer."""
    FREE_TRIES = 5
    WINDOW = 900

    def __init__(self, clock=time.time):
        self.clock = clock
        self._fails = {}

    def wait_seconds(self, address) -> int:
        now = self.clock()
        fails = [t for t in self._fails.get(address, []) if now - t < self.WINDOW]
        self._fails[address] = fails
        if len(fails) < self.FREE_TRIES:
            return 0
        delay = min(self.WINDOW, 2 ** (len(fails) - self.FREE_TRIES) * 15)
        return max(0, int(fails[-1] + delay - now))

    def failed(self, address):
        self._fails.setdefault(address, []).append(self.clock())

    def succeeded(self, address):
        self._fails.pop(address, None)
