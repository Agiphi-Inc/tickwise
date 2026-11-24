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
    public_budget: float = 1.0      # share of Kalshi's per-IP public data limit this install may use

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
        # A staging copy on the same server must leave Kalshi's per-IP budget to production.
        public_budget=max(0.05, min(1.0, float(merged.get("TICKWISE_PUBLIC_BUDGET") or 1.0))),
    )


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
    return errors
