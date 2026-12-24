"""Settings, read once from the environment (and an optional .env file in the data dir).

Two modes (TICKWISE_MODE; selfhost unless set):
  hosted   - the public, multi-tenant service. PAPER ONLY: it never stores a Kalshi key
             and can never place a real order, whatever else is configured.
  selfhost - one person runs Tickwise on their own machine with their own Kalshi key.
             Password sign-in, a Slack webhook for alerts, and real-money trading only
             when the owner sets TICKWISE_LIVE_TRADING_ENABLED=true.

Nothing tenant-specific lives here. Every Kalshi key, Slack token and alert destination
belongs to a tenant and is stored encrypted in the database.
"""
import os
from dataclasses import dataclass
from pathlib import Path


def _read_env_file(path: Path) -> dict:
    values = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def _flag(value: str) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    mode: str                       # "hosted" or "selfhost"
    data_dir: Path
    database_path: Path
    public_url: str                 # e.g. https://tickwise.example.com (no trailing slash)
    session_secret: str             # signs dashboard sessions and login links
    master_key: str                 # Fernet key that encrypts tenant secrets
    slack_client_id: str
    slack_client_secret: str
    slack_signing_secret: str
    # Real-money switch. While False, no bot can place a real order, whatever its own
    # settings say. Always False in hosted mode (see config_errors).
    live_trading_enabled: bool
    kalshi_api_base: str
    max_lot_size: int
    admin_password_hash: str = ""   # selfhost sign-in (scripts/new_secrets.py --selfhost)
    # Email sign-in (hosted only): one-time links sent through this SMTP server.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""             # e.g. "Tickwise <signin@agiphi.com>"
    smtp_tls: str = "starttls"      # "starttls", "ssl" or "none"
    engine_workers: int = 1         # worker processes; tenants are split between them
    demo_enabled: bool = False      # hosted: a public paper bot shown live on the home page
    engine_isolation: str = "shared"   # "tenant": one process per workspace plus a market-data feed
    engine_max_tenants: int = 24       # most workspace processes at once (memory bound)
    public_budget: float = 1.0      # share of Kalshi's per-IP public data limit this install may use
    # Billing (hosted only). "off" during the beta: no plan limits, no payment pages.
    # "test" uses Stripe test mode (staging). "live" also needs billing_terms_approved, set only
    # once a lawyer has reviewed the terms (see config_errors).
    billing_mode: str = "off"
    billing_terms_approved: str = ""   # e.g. "2027-01-15 reviewed by <firm>"
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_pro: str = ""
    stripe_price_team: str = ""
    # Hosted OAuth-only live trading (never raw RSA keys). Requires billing_terms_approved.
    oauth_trading_enabled: bool = False
    # Kalshi account linking (OAuth 2.0 + PKCE). All four come from Kalshi per
    # environment (demo first). Empty means the feature is off.
    kalshi_oauth_client_id: str = ""
    kalshi_oauth_authorize_url: str = ""
    kalshi_oauth_token_url: str = ""
    kalshi_oauth_revoke_url: str = ""
    kalshi_oauth_client_secret: str = ""
    notify_email: str = ""          # hosted operator alerts (signups, OAuth, billing, /support)
    polymarket_gamma_base: str = "https://gamma-api.polymarket.com"
    polymarket_clob_base: str = "https://clob.polymarket.com"

    @property
    def hosted(self) -> bool:
        return self.mode == "hosted"

    @property
    def selfhost(self) -> bool:
        return self.mode == "selfhost"

    @property
    def email_signin(self) -> bool:
        """Email sign-in links exist only on the hosted service, once an SMTP server is set."""
        return self.hosted and bool(self.smtp_host and self.smtp_from)

    @property
    def oauth_ready(self) -> bool:
        """Account linking is offered on self-host, or on hosted when explicitly enabled."""
        allowed = self.selfhost or (self.hosted and self.oauth_trading_enabled)
        return allowed and all((self.kalshi_oauth_client_id, self.kalshi_oauth_authorize_url,
                                self.kalshi_oauth_token_url, self.kalshi_oauth_revoke_url))

    @property
    def live_possible(self) -> bool:
        """Whether this install can hold any live credential (self-host key/OAuth, or hosted OAuth)."""
        return self.keys_allowed or (self.hosted and self.oauth_trading_enabled and self.oauth_ready)

    @property
    def live_active(self) -> bool:
        """Whether live trading is switched on for this install."""
        return (self.keys_allowed and self.live_trading_enabled) or (
            self.hosted and self.oauth_trading_enabled and self.oauth_ready)

    @property
    def keys_allowed(self) -> bool:
        """Only a self-hosted Tickwise may hold a Kalshi key."""
        return self.selfhost


def load_settings(environ=None) -> Settings:
    env = dict(os.environ if environ is None else environ)
    data_dir = Path(env.get("TICKWISE_DATA_DIR") or "./data").resolve()
    merged = {**_read_env_file(data_dir / ".env"), **{k: v for k, v in env.items() if v}}
    mode = str(merged.get("TICKWISE_MODE") or "selfhost").strip().lower()
    return Settings(
        mode=mode,
        data_dir=data_dir,
        database_path=Path(merged.get("TICKWISE_DATABASE") or data_dir / "tickwise.db"),
        public_url=str(merged.get("TICKWISE_PUBLIC_URL") or "http://localhost:8000").rstrip("/"),
        session_secret=merged.get("TICKWISE_SESSION_SECRET", ""),
        master_key=merged.get("TICKWISE_MASTER_KEY", ""),
        slack_client_id=merged.get("SLACK_CLIENT_ID", ""),
        slack_client_secret=merged.get("SLACK_CLIENT_SECRET", ""),
        slack_signing_secret=merged.get("SLACK_SIGNING_SECRET", ""),
        live_trading_enabled=_flag(merged.get("TICKWISE_LIVE_TRADING_ENABLED", "false")),
        kalshi_api_base=str(merged.get("KALSHI_API_BASE") or "https://external-api.kalshi.com/trade-api/v2").rstrip("/"),
        max_lot_size=max(1, int(merged.get("TICKWISE_MAX_LOT_SIZE") or 100)),
        admin_password_hash=merged.get("TICKWISE_ADMIN_PASSWORD_HASH", ""),
        smtp_host=merged.get("TICKWISE_SMTP_HOST", ""),
        smtp_port=int(merged.get("TICKWISE_SMTP_PORT") or 587),
        smtp_user=merged.get("TICKWISE_SMTP_USER", ""),
        smtp_password=merged.get("TICKWISE_SMTP_PASSWORD", ""),
        smtp_from=merged.get("TICKWISE_SMTP_FROM", ""),
        smtp_tls=str(merged.get("TICKWISE_SMTP_TLS") or "starttls").strip().lower(),
        # Hosted: 2 workers by default so one stuck or crashed worker never stops every tenant.
        engine_workers=max(1, min(8, int(merged.get("TICKWISE_ENGINE_WORKERS") or (2 if mode == "hosted" else 1)))),
        demo_enabled=mode == "hosted" and _flag(merged.get("TICKWISE_DEMO", "true")),
        # Hosted: one engine process per workspace. Self-host has one workspace, so one process.
        engine_isolation=str(merged.get("TICKWISE_ENGINE_ISOLATION") or ("tenant" if mode == "hosted" else "shared")).strip().lower(),
        engine_max_tenants=max(1, min(200, int(merged.get("TICKWISE_ENGINE_MAX_TENANTS") or 24))),
        # A staging copy on the same server must leave Kalshi's per-IP budget to production.
        public_budget=max(0.05, min(1.0, float(merged.get("TICKWISE_PUBLIC_BUDGET") or 1.0))),
        billing_mode=str(merged.get("TICKWISE_BILLING") or "off").strip().lower(),
        billing_terms_approved=str(merged.get("TICKWISE_BILLING_TERMS_APPROVED") or "").strip(),
        stripe_secret_key=merged.get("STRIPE_SECRET_KEY", ""),
        stripe_webhook_secret=merged.get("STRIPE_WEBHOOK_SECRET", ""),
        stripe_price_pro=merged.get("STRIPE_PRICE_PRO", ""),
        stripe_price_team=merged.get("STRIPE_PRICE_TEAM", ""),
        oauth_trading_enabled=_flag(merged.get("TICKWISE_OAUTH_TRADING_ENABLED", "")),
        kalshi_oauth_client_id=merged.get("KALSHI_OAUTH_CLIENT_ID", ""),
        kalshi_oauth_authorize_url=merged.get("KALSHI_OAUTH_AUTHORIZE_URL", ""),
        kalshi_oauth_token_url=merged.get("KALSHI_OAUTH_TOKEN_URL", ""),
        kalshi_oauth_revoke_url=merged.get("KALSHI_OAUTH_REVOKE_URL", ""),
        kalshi_oauth_client_secret=merged.get("KALSHI_OAUTH_CLIENT_SECRET", ""),
        notify_email=str(merged.get("TICKWISE_NOTIFY_EMAIL") if "TICKWISE_NOTIFY_EMAIL" in merged else ("contact@agiphi.com" if mode == "hosted" else "")).strip(),
        polymarket_gamma_base=str(merged.get("POLYMARKET_GAMMA_BASE") or "https://gamma-api.polymarket.com").rstrip("/"),
        polymarket_clob_base=str(merged.get("POLYMARKET_CLOB_BASE") or "https://clob.polymarket.com").rstrip("/"),
    )


def loose_env_file(settings: Settings):
    """The settings file's path if other users on the machine can read it, else None. It holds
    the master key that decrypts the stored Kalshi key, so it should be readable by its owner only."""
    path = settings.data_dir / ".env"
    try:
        return str(path) if path.stat().st_mode & 0o077 else None
    except OSError:
        return None


def missing_required(settings: Settings) -> list:
    """Names of settings the service cannot run without."""
    required = {
        "TICKWISE_SESSION_SECRET": settings.session_secret,
        "TICKWISE_MASTER_KEY": settings.master_key,
    }
    if settings.selfhost:
        required["TICKWISE_ADMIN_PASSWORD_HASH"] = settings.admin_password_hash
    return [name for name, value in required.items() if not value]


def config_errors(settings: Settings) -> list:
    """Settings that must stop the service from starting, with the reason."""
    errors = [f"missing setting {name}" for name in missing_required(settings)]
    if settings.mode not in ("hosted", "selfhost"):
        errors.append(f"TICKWISE_MODE must be hosted or selfhost (got {settings.mode!r})")
    if settings.smtp_tls not in ("starttls", "ssl", "none"):
        errors.append(f"TICKWISE_SMTP_TLS must be starttls, ssl or none (got {settings.smtp_tls!r})")
    if settings.hosted and settings.live_trading_enabled:
        errors.append("TICKWISE_LIVE_TRADING_ENABLED=true is not allowed in hosted mode: the hosted service is "
                      "paper-only. Real-money trading needs a self-hosted Tickwise (docs/SELF_HOST.md).")
    if settings.hosted and settings.oauth_trading_enabled and not settings.billing_terms_approved:
        errors.append("TICKWISE_OAUTH_TRADING_ENABLED=true on hosted needs TICKWISE_BILLING_TERMS_APPROVED set")
    if settings.engine_isolation not in ("tenant", "shared"):
        errors.append(f"TICKWISE_ENGINE_ISOLATION must be tenant or shared (got {settings.engine_isolation!r})")
    if settings.billing_mode in ("test", "live") and settings.engine_isolation != "tenant":
        errors.append("paid plans need TICKWISE_ENGINE_ISOLATION=tenant (one engine process per workspace)")
    errors += billing_errors(settings)
    return errors


def billing_errors(settings: Settings) -> list:
    """Billing must be fully and consistently configured, and live billing needs the terms approved."""
    mode = settings.billing_mode
    if mode == "off":
        return []
    if mode not in ("test", "live"):
        return [f"TICKWISE_BILLING must be off, test or live (got {mode!r})"]
    if not settings.hosted:
        return ["TICKWISE_BILLING is only for the hosted service; a self-hosted Tickwise is never billed"]
    errors = [f"TICKWISE_BILLING={mode} needs {name}" for name, value in (
        ("STRIPE_SECRET_KEY", settings.stripe_secret_key), ("STRIPE_WEBHOOK_SECRET", settings.stripe_webhook_secret),
        ("STRIPE_PRICE_PRO", settings.stripe_price_pro), ("STRIPE_PRICE_TEAM", settings.stripe_price_team)) if not value]
    key = settings.stripe_secret_key
    if key and not key.startswith((f"sk_{mode}_", f"rk_{mode}_")):
        errors.append(f"TICKWISE_BILLING={mode} needs a Stripe {mode}-mode key (sk_{mode}_… or rk_{mode}_…)")
    if mode == "live" and not settings.billing_terms_approved:
        errors.append("TICKWISE_BILLING=live needs TICKWISE_BILLING_TERMS_APPROVED: paid plans open only after "
                      "the terms, privacy policy and pricing have been reviewed by a lawyer")
    if not settings.public_url.startswith("https://"):
        errors.append("TICKWISE_BILLING needs an https:// TICKWISE_PUBLIC_URL")
    return errors
