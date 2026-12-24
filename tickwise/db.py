"""SQLite storage. Every read and write of tenant data takes the tenant id explicitly.

There is no function that returns another tenant's rows: a query for a bot, an order or a
credential always filters on tenant_id, so a bug in a caller cannot cross tenants by
forgetting a WHERE clause. Secrets are stored only in sealed (encrypted) form.
"""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .polymarket import normalize_ticker

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    slack_team_id TEXT UNIQUE,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    emergency_stop INTEGER NOT NULL DEFAULT 0,
    account_daily_loss_dollars REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS slack_installs (
    tenant_id TEXT PRIMARY KEY REFERENCES tenants(id),
    bot_token_sealed TEXT,
    webhook_url_sealed TEXT,
    channel_name TEXT,
    installed_by TEXT,
    installed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kalshi_credentials (
    tenant_id TEXT PRIMARY KEY REFERENCES tenants(id),
    key_id_sealed TEXT NOT NULL,
    private_key_sealed TEXT NOT NULL,
    key_id_hint TEXT NOT NULL,
    verified_at REAL,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS kalshi_oauth_links (
    tenant_id TEXT PRIMARY KEY REFERENCES tenants(id),
    tokens_sealed TEXT NOT NULL,
    linked_at REAL NOT NULL,
    refreshed_at REAL NOT NULL,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    name TEXT NOT NULL,
    series_ticker TEXT NOT NULL,
    rule_json TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'paper',          -- 'paper' or 'live'
    live_confirmed_at REAL,
    enabled INTEGER NOT NULL DEFAULT 0,
    shadow_of TEXT,                               -- a paper bot shadowing a live bot
    paper_balance_dollars REAL NOT NULL DEFAULT 1000,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status_text TEXT
);
CREATE INDEX IF NOT EXISTS bots_tenant ON bots(tenant_id);
CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    market_ticker TEXT NOT NULL,
    side TEXT NOT NULL,                           -- 'yes' or 'no'
    contracts REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_fees REAL NOT NULL DEFAULT 0,
    opened_at REAL NOT NULL,
    closed_at REAL,
    exit_price REAL,
    exit_reason TEXT,
    pnl_dollars REAL
);
CREATE INDEX IF NOT EXISTS positions_bot ON positions(tenant_id, bot_id);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,                          -- our client order id
    tenant_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    exchange_order_id TEXT,
    market_ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    action TEXT NOT NULL,                         -- 'buy' or 'sell'
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    filled REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                         -- submitted, resting, filled, canceled, rejected
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS orders_bot ON orders(tenant_id, bot_id);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT,
    at REAL NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS email_accounts (
    email TEXT PRIMARY KEY,                       -- lower-cased address
    tenant_id TEXT NOT NULL UNIQUE REFERENCES tenants(id),
    created_at REAL NOT NULL,
    last_signin_at REAL
);
CREATE TABLE IF NOT EXISTS engine_heartbeats (
    worker TEXT PRIMARY KEY,                      -- "parent", "w0", "w1", ...
    at REAL NOT NULL,
    pid INTEGER,
    started_at REAL,
    bots INTEGER NOT NULL DEFAULT 0,
    slow_steps INTEGER NOT NULL DEFAULT 0,
    kalshi_ok_at REAL,
    kalshi_trading INTEGER,
    restarts INTEGER NOT NULL DEFAULT 0,
    version TEXT
);
CREATE TABLE IF NOT EXISTS used_tokens (
    nonce TEXT PRIMARY KEY,                       -- single-use sign-in links already redeemed
    used_at REAL NOT NULL
);
"""


class Database:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    # ---- tenants -------------------------------------------------------------
    def upsert_tenant_for_slack(self, team_id: str, name: str) -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT id FROM tenants WHERE slack_team_id = ?", (team_id,)).fetchone()
            if row:
                conn.execute("UPDATE tenants SET name = ? WHERE id = ?", (name, row["id"]))
                return row["id"]
            tenant_id = "t_" + uuid.uuid4().hex[:16]
            conn.execute("INSERT INTO tenants (id, slack_team_id, name, created_at) VALUES (?, ?, ?, ?)",
                         (tenant_id, team_id, name, time.time()))
            return tenant_id

    def tenant_for_email(self, email: str) -> str:
        """The private tenant of one email address, created on its first sign-in."""
        email = email.strip().lower()
        with self.connect() as conn:
            row = conn.execute("SELECT tenant_id FROM email_accounts WHERE email = ?", (email,)).fetchone()
            if row:
                conn.execute("UPDATE email_accounts SET last_signin_at = ? WHERE email = ?", (time.time(), email))
                return row["tenant_id"]
            tenant_id = "t_" + uuid.uuid4().hex[:16]
            now = time.time()
            conn.execute("INSERT INTO tenants (id, slack_team_id, name, created_at) VALUES (?, NULL, ?, ?)",
                         (tenant_id, email, now))
            conn.execute("INSERT INTO email_accounts (email, tenant_id, created_at, last_signin_at) VALUES (?, ?, ?, ?)",
                         (email, tenant_id, now, now))
            return tenant_id

    DEMO_TENANT = "t_demo"

    def ensure_demo(self, bot_name: str, series_ticker: str, rule: dict) -> str:
        """The public demonstration account: one paper bot that anyone can watch on the home page.
        Nobody can sign in to it (it has no Slack workspace and no email address). Returns its bot id."""
        with self.connect() as conn:
            if not conn.execute("SELECT 1 FROM tenants WHERE id = ?", (self.DEMO_TENANT,)).fetchone():
                conn.execute("INSERT INTO tenants (id, slack_team_id, name, created_at) VALUES (?, NULL, ?, ?)",
                             (self.DEMO_TENANT, "Tickwise demo", time.time()))
            row = conn.execute("SELECT id FROM bots WHERE tenant_id = ? ORDER BY created_at LIMIT 1",
                               (self.DEMO_TENANT,)).fetchone()
        if row:
            return row["id"]
        bot_id = self.create_bot(self.DEMO_TENANT, bot_name, series_ticker, rule, "system")
        self.set_bot_enabled(self.DEMO_TENANT, bot_id, True, "system")
        return bot_id

    def use_token_once(self, nonce: str, keep_seconds: float = 86400) -> bool:
        """True the first time a nonce is seen, False after. Survives restarts."""
        now = time.time()
        with self.connect() as conn:
            conn.execute("DELETE FROM used_tokens WHERE used_at < ?", (now - keep_seconds,))
            cur = conn.execute("INSERT OR IGNORE INTO used_tokens (nonce, used_at) VALUES (?, ?)", (nonce, now))
            return cur.rowcount == 1

    # ---- engine health (no tenant data) ---------------------------------------------
    HEARTBEAT_FIELDS = ("pid", "started_at", "bots", "slow_steps", "kalshi_ok_at", "kalshi_trading", "restarts", "version")

    def heartbeat(self, worker: str, **fields):
        fields = {k: v for k, v in fields.items() if k in self.HEARTBEAT_FIELDS}
        cols = ["worker", "at", *fields]
        vals = [worker, time.time(), *fields.values()]
        updates = ", ".join(f"{c} = excluded.{c}" for c in cols[1:])
        with self.connect() as conn:
            conn.execute(f"INSERT INTO engine_heartbeats ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
                         f"ON CONFLICT(worker) DO UPDATE SET {updates}", vals)

    def heartbeats(self) -> list:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM engine_heartbeats ORDER BY worker")]

    def forget_heartbeat(self, worker: str):
        with self.connect() as conn:
            conn.execute("DELETE FROM engine_heartbeats WHERE worker = ?", (worker,))

    def clear_heartbeats(self):
        with self.connect() as conn:
            conn.execute("DELETE FROM engine_heartbeats")

    LOCAL_TENANT = "t_local"

    def ensure_local_tenant(self, name="My Tickwise") -> str:
        """Self-hosted: the one tenant this installation has."""
        with self.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO tenants (id, slack_team_id, name, created_at) VALUES (?, NULL, ?, ?)",
                         (self.LOCAL_TENANT, name, time.time()))
        return self.LOCAL_TENANT

    def tenant(self, tenant_id: str):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
            return dict(row) if row else None

    def tenant_for_slack(self, team_id: str):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tenants WHERE slack_team_id = ?", (team_id,)).fetchone()
            return dict(row) if row else None

    def all_tenant_ids(self) -> list:
        with self.connect() as conn:
            return [r["id"] for r in conn.execute("SELECT id FROM tenants ORDER BY created_at")]

    def set_emergency_stop(self, tenant_id: str, on: bool, actor: str):
        with self.connect() as conn:
            conn.execute("UPDATE tenants SET emergency_stop = ? WHERE id = ?", (1 if on else 0, tenant_id))
        self.audit(tenant_id, actor, "emergency_stop_on" if on else "emergency_stop_off")

    def set_account_daily_loss(self, tenant_id: str, dollars: float, actor: str):
        dollars = max(0.0, float(dollars))
        with self.connect() as conn:
            conn.execute("UPDATE tenants SET account_daily_loss_dollars = ? WHERE id = ?", (dollars, tenant_id))
        self.audit(tenant_id, actor, "account_daily_loss", f"{dollars:.2f}")

    # ---- slack ---------------------------------------------------------------
    def save_slack_install(self, tenant_id, bot_token_sealed, webhook_url_sealed, channel_name, installed_by):
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO slack_installs (tenant_id, bot_token_sealed, webhook_url_sealed, channel_name, installed_by, installed_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(tenant_id) DO UPDATE SET bot_token_sealed=excluded.bot_token_sealed, "
                "webhook_url_sealed=excluded.webhook_url_sealed, channel_name=excluded.channel_name, "
                "installed_by=excluded.installed_by, installed_at=excluded.installed_at",
                (tenant_id, bot_token_sealed, webhook_url_sealed, channel_name, installed_by, time.time()))
        self.audit(tenant_id, installed_by, "slack_installed", channel_name)

    def save_alert_webhook(self, tenant_id, webhook_url_sealed, label, actor):
        """Self-hosted: an incoming-webhook URL pasted by the owner (no Slack app install)."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO slack_installs (tenant_id, bot_token_sealed, webhook_url_sealed, channel_name, installed_by, installed_at) "
                "VALUES (?, NULL, ?, ?, ?, ?) ON CONFLICT(tenant_id) DO UPDATE SET webhook_url_sealed=excluded.webhook_url_sealed, "
                "channel_name=excluded.channel_name, installed_by=excluded.installed_by, installed_at=excluded.installed_at",
                (tenant_id, webhook_url_sealed, label, actor, time.time()))
        self.audit(tenant_id, actor, "alert_webhook_saved" if webhook_url_sealed else "alert_webhook_removed", label)

    def slack_install(self, tenant_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM slack_installs WHERE tenant_id = ?", (tenant_id,)).fetchone()
            return dict(row) if row else None

    # ---- kalshi credentials -------------------------------------------------
    def save_kalshi_credentials(self, tenant_id, key_id_sealed, private_key_sealed, key_id_hint, actor):
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO kalshi_credentials (tenant_id, key_id_sealed, private_key_sealed, key_id_hint, verified_at, last_error) "
                "VALUES (?, ?, ?, ?, ?, NULL) ON CONFLICT(tenant_id) DO UPDATE SET key_id_sealed=excluded.key_id_sealed, "
                "private_key_sealed=excluded.private_key_sealed, key_id_hint=excluded.key_id_hint, "
                "verified_at=excluded.verified_at, last_error=NULL",
                (tenant_id, key_id_sealed, private_key_sealed, key_id_hint, time.time()))
        self.audit(tenant_id, actor, "kalshi_key_saved", key_id_hint)

    def kalshi_credentials(self, tenant_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM kalshi_credentials WHERE tenant_id = ?", (tenant_id,)).fetchone()
            return dict(row) if row else None

    def delete_kalshi_credentials(self, tenant_id, actor):
        with self.connect() as conn:
            conn.execute("DELETE FROM kalshi_credentials WHERE tenant_id = ?", (tenant_id,))
        self.audit(tenant_id, actor, "kalshi_key_deleted")

    # ---- kalshi oauth link (self-host only; the sealed value is the whole token pair) ------
    def save_oauth_link(self, tenant_id, tokens_sealed, refreshed_at, actor=None):
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO kalshi_oauth_links (tenant_id, tokens_sealed, linked_at, refreshed_at, last_error) "
                "VALUES (?, ?, ?, ?, NULL) ON CONFLICT(tenant_id) DO UPDATE SET tokens_sealed=excluded.tokens_sealed, "
                "refreshed_at=excluded.refreshed_at, last_error=NULL", (tenant_id, tokens_sealed, now, refreshed_at))
        if actor:
            self.audit(tenant_id, actor, "kalshi_account_linked")

    def oauth_link(self, tenant_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM kalshi_oauth_links WHERE tenant_id = ?", (tenant_id,)).fetchone()
            return dict(row) if row else None

    def set_oauth_error(self, tenant_id, text):
        with self.connect() as conn:
            conn.execute("UPDATE kalshi_oauth_links SET last_error = ? WHERE tenant_id = ?", (text, tenant_id))

    def delete_oauth_link(self, tenant_id, actor):
        with self.connect() as conn:
            conn.execute("DELETE FROM kalshi_oauth_links WHERE tenant_id = ?", (tenant_id,))
        self.audit(tenant_id, actor, "kalshi_account_unlinked")

    def purge_all_kalshi_credentials(self, keep_oauth: bool = False) -> int:
        """Hosted mode: no Kalshi key may exist. Deletes every stored key and, unless hosted OAuth
        trading is enabled, deletes OAuth links and returns every live bot to paper (stopped)."""
        with self.connect() as conn:
            tenants = [r["tenant_id"] for r in conn.execute("SELECT tenant_id FROM kalshi_credentials")]
            conn.execute("DELETE FROM kalshi_credentials")
            if not keep_oauth:
                conn.execute("DELETE FROM kalshi_oauth_links")
                conn.execute("UPDATE bots SET mode = 'paper', live_confirmed_at = NULL, enabled = 0, updated_at = ? WHERE mode = 'live'",
                             (time.time(),))
        for tenant_id in tenants:
            self.audit(tenant_id, "system", "kalshi_key_deleted", "hosted mode keeps no Kalshi keys")
        return len(tenants)

    # ---- bots ----------------------------------------------------------------
    def create_bot(self, tenant_id, name, series_ticker, rule: dict, actor, shadow_of=None, paper_balance=1000.0) -> str:
        bot_id = "b_" + uuid.uuid4().hex[:16]
        now = time.time()
        with self.connect() as conn:
            if shadow_of:
                ok = conn.execute("SELECT 1 FROM bots WHERE id = ? AND tenant_id = ?", (shadow_of, tenant_id)).fetchone()
                if not ok:
                    raise PermissionError("shadow target is not this tenant's bot")
            conn.execute(
                "INSERT INTO bots (id, tenant_id, name, series_ticker, rule_json, mode, enabled, shadow_of, "
                "paper_balance_dollars, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'paper', 0, ?, ?, ?, ?)",
                (bot_id, tenant_id, name, normalize_ticker(series_ticker), json.dumps(rule, sort_keys=True), shadow_of,
                 float(paper_balance), now, now))
        self.audit(tenant_id, actor, "bot_created", f"{bot_id} {series_ticker}")
        return bot_id

    def bots(self, tenant_id) -> list:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM bots WHERE tenant_id = ? ORDER BY created_at", (tenant_id,)).fetchall()
            return [self._bot(r) for r in rows]

    def bot(self, tenant_id, bot_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM bots WHERE id = ? AND tenant_id = ?", (bot_id, tenant_id)).fetchone()
            return self._bot(row) if row else None

    def enabled_bots(self) -> list:
        """For the engine supervisor only: (tenant_id, bot) pairs of every running bot."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM bots WHERE enabled = 1 ORDER BY tenant_id, created_at").fetchall()
            return [self._bot(r) for r in rows]

    def runnable_bots(self) -> list:
        """For the engine only: every running bot, plus stopped bots that still hold a position
        (those keep a runner so the position is settled or exited; they open nothing new)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bots WHERE enabled = 1 OR id IN (SELECT bot_id FROM positions WHERE closed_at IS NULL) "
                "ORDER BY tenant_id, created_at").fetchall()
            return [self._bot(r) for r in rows]

    def watched_markets(self):
        """For the market-data feed only: (series of running bots, markets with an open position).
        Tickers only; no tenant data leaves the database through this."""
        with self.connect() as conn:
            series = {r[0] for r in conn.execute(
                "SELECT DISTINCT series_ticker FROM bots WHERE enabled = 1 "
                "OR id IN (SELECT bot_id FROM positions WHERE closed_at IS NULL)")}
            tickers = {r[0] for r in conn.execute("SELECT DISTINCT market_ticker FROM positions WHERE closed_at IS NULL")}
        return series, tickers

    def update_bot_rule(self, tenant_id, bot_id, name, series_ticker, rule: dict, actor):
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE bots SET name = ?, series_ticker = ?, rule_json = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (name, normalize_ticker(series_ticker), json.dumps(rule, sort_keys=True), time.time(), bot_id, tenant_id))
            if cur.rowcount != 1:
                raise PermissionError("no such bot for this tenant")
        self.audit(tenant_id, actor, "bot_rule_updated", bot_id)

    def set_bot_enabled(self, tenant_id, bot_id, enabled: bool, actor):
        with self.connect() as conn:
            cur = conn.execute("UPDATE bots SET enabled = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                               (1 if enabled else 0, time.time(), bot_id, tenant_id))
            if cur.rowcount != 1:
                raise PermissionError("no such bot for this tenant")
        self.audit(tenant_id, actor, "bot_started" if enabled else "bot_stopped", bot_id)

    def set_bot_mode(self, tenant_id, bot_id, mode: str, actor):
        if mode not in ("paper", "live"):
            raise ValueError("mode must be paper or live")
        confirmed = time.time() if mode == "live" else None
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE bots SET mode = ?, live_confirmed_at = ?, enabled = 0, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (mode, confirmed, time.time(), bot_id, tenant_id))
            if cur.rowcount != 1:
                raise PermissionError("no such bot for this tenant")
        self.audit(tenant_id, actor, f"bot_mode_{mode}", bot_id)

    def set_bot_status(self, tenant_id, bot_id, text: str):
        with self.connect() as conn:
            conn.execute("UPDATE bots SET status_text = ? WHERE id = ? AND tenant_id = ?", (text[:300], bot_id, tenant_id))

    def delete_bot(self, tenant_id, bot_id, actor):
        with self.connect() as conn:
            open_pos = conn.execute("SELECT COUNT(*) FROM positions WHERE tenant_id = ? AND bot_id = ? AND closed_at IS NULL",
                                    (tenant_id, bot_id)).fetchone()[0]
            if open_pos:
                raise ValueError("this bot still holds a position; wait until it settles")
            cur = conn.execute("DELETE FROM bots WHERE id = ? AND tenant_id = ?", (bot_id, tenant_id))
            if cur.rowcount != 1:
                raise PermissionError("no such bot for this tenant")
        self.audit(tenant_id, actor, "bot_deleted", bot_id)

    @staticmethod
    def _bot(row):
        bot = dict(row)
        bot["rule"] = json.loads(bot.pop("rule_json"))
        bot["enabled"] = bool(bot["enabled"])
        return bot

    # ---- orders and positions -----------------------------------------------
    def record_order(self, tenant_id, bot_id, mode, order_id, market_ticker, side, action, price, contracts, status,
                     exchange_order_id=None, note=None):
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO orders (id, tenant_id, bot_id, mode, exchange_order_id, market_ticker, side, action, price, "
                "contracts, status, created_at, updated_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (order_id, tenant_id, bot_id, mode, exchange_order_id, market_ticker, side, action, price, contracts,
                 status, now, now, note))

    def update_order(self, tenant_id, order_id, *, status=None, filled=None, exchange_order_id=None, note=None):
        sets, args = ["updated_at = ?"], [time.time()]
        for column, value in (("status", status), ("filled", filled), ("exchange_order_id", exchange_order_id), ("note", note)):
            if value is not None:
                sets.append(f"{column} = ?")
                args.append(value)
        with self.connect() as conn:
            conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id = ? AND tenant_id = ?", (*args, order_id, tenant_id))

    def orders(self, tenant_id, bot_id=None, limit=100) -> list:
        with self.connect() as conn:
            if bot_id:
                rows = conn.execute("SELECT * FROM orders WHERE tenant_id = ? AND bot_id = ? ORDER BY created_at DESC LIMIT ?",
                                    (tenant_id, bot_id, limit)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM orders WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                                    (tenant_id, limit)).fetchall()
            return [dict(r) for r in rows]

    # ---- small settings kept in the database ---------------------------------------------
    def get_meta(self, key: str, default=None):
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value):
        with self.connect() as conn:
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                         (key, str(value)))

    # ---- orders and markets the engine must not lose track of ---------------------------
    def unresolved_orders(self, tenant_id, bot_id, mode="live") -> list:
        """Buy orders whose outcome the engine never recorded (it stopped, or the exchange did not answer)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE tenant_id = ? AND bot_id = ? AND mode = ? AND action = 'buy' "
                "AND status IN ('submitted', 'resting', 'unknown') ORDER BY created_at", (tenant_id, bot_id, mode)).fetchall()
            return [dict(r) for r in rows]

    def traded_market(self, tenant_id, bot_id, market_ticker) -> bool:
        """True once this bot holds, held or may hold a position in the market (one entry per market)."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM positions WHERE tenant_id = ? AND bot_id = ? AND market_ticker = ? LIMIT 1",
                            (tenant_id, bot_id, market_ticker)).fetchone():
                return True
            return bool(conn.execute(
                "SELECT 1 FROM orders WHERE tenant_id = ? AND bot_id = ? AND market_ticker = ? AND action = 'buy' "
                "AND status IN ('filled', 'unknown') LIMIT 1", (tenant_id, bot_id, market_ticker)).fetchone())

    def split_position(self, tenant_id, position_id, sold, exit_price, reason, pnl_dollars) -> bool:
        """Part of an open position was sold: book that part as closed and keep the rest open.
        Entry fees are shared in proportion to the contracts."""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE id = ? AND tenant_id = ? AND closed_at IS NULL",
                               (position_id, tenant_id)).fetchone()
            if not row or not 0 < sold < row["contracts"]:
                return False
            share = sold / row["contracts"]
            now = time.time()
            conn.execute("UPDATE positions SET contracts = ?, entry_fees = ? WHERE id = ?",
                         (row["contracts"] - sold, row["entry_fees"] * (1 - share), position_id))
            conn.execute(
                "INSERT INTO positions (id, tenant_id, bot_id, mode, market_ticker, side, contracts, entry_price, entry_fees, "
                "opened_at, closed_at, exit_price, exit_reason, pnl_dollars) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("p_" + uuid.uuid4().hex[:16], tenant_id, row["bot_id"], row["mode"], row["market_ticker"], row["side"],
                 sold, row["entry_price"], row["entry_fees"] * share, row["opened_at"], now, exit_price, reason, pnl_dollars))
        return True

    def live_closed_positions(self, tenant_id, since) -> list:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM positions WHERE tenant_id = ? AND mode = 'live' AND closed_at IS NOT NULL "
                                "AND closed_at >= ? ORDER BY closed_at DESC", (tenant_id, float(since))).fetchall()
            return [dict(r) for r in rows]

    def open_position(self, tenant_id, bot_id, mode, market_ticker, side, contracts, entry_price, entry_fees=0.0) -> str:
        position_id = "p_" + uuid.uuid4().hex[:16]
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO positions (id, tenant_id, bot_id, mode, market_ticker, side, contracts, entry_price, entry_fees, opened_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (position_id, tenant_id, bot_id, mode, market_ticker, side, contracts, entry_price, entry_fees, time.time()))
        return position_id

    def close_position(self, tenant_id, position_id, exit_price, reason, pnl_dollars):
        with self.connect() as conn:
            conn.execute(
                "UPDATE positions SET closed_at = ?, exit_price = ?, exit_reason = ?, pnl_dollars = ? "
                "WHERE id = ? AND tenant_id = ? AND closed_at IS NULL",
                (time.time(), exit_price, reason, pnl_dollars, position_id, tenant_id))

    def open_positions(self, tenant_id, bot_id=None) -> list:
        with self.connect() as conn:
            if bot_id:
                rows = conn.execute("SELECT * FROM positions WHERE tenant_id = ? AND bot_id = ? AND closed_at IS NULL",
                                    (tenant_id, bot_id)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM positions WHERE tenant_id = ? AND closed_at IS NULL", (tenant_id,)).fetchall()
            return [dict(r) for r in rows]

    def closed_positions(self, tenant_id, bot_id=None, since=None, limit=500) -> list:
        since = 0.0 if since is None else float(since)
        with self.connect() as conn:
            if bot_id:
                rows = conn.execute(
                    "SELECT * FROM positions WHERE tenant_id = ? AND bot_id = ? AND closed_at IS NOT NULL AND closed_at >= ? "
                    "ORDER BY closed_at DESC LIMIT ?", (tenant_id, bot_id, since, limit)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM positions WHERE tenant_id = ? AND closed_at IS NOT NULL AND closed_at >= ? "
                    "ORDER BY closed_at DESC LIMIT ?", (tenant_id, since, limit)).fetchall()
            return [dict(r) for r in rows]

    def realized_pnl(self, tenant_id, since, bot_id=None, mode=None) -> float:
        query = "SELECT COALESCE(SUM(pnl_dollars), 0) FROM positions WHERE tenant_id = ? AND closed_at >= ?"
        args = [tenant_id, float(since)]
        if bot_id:
            query += " AND bot_id = ?"
            args.append(bot_id)
        if mode:
            query += " AND mode = ?"
            args.append(mode)
        with self.connect() as conn:
            return float(conn.execute(query, args).fetchone()[0])

    def adjust_paper_balance(self, tenant_id, bot_id, delta):
        with self.connect() as conn:
            conn.execute("UPDATE bots SET paper_balance_dollars = paper_balance_dollars + ? WHERE id = ? AND tenant_id = ?",
                         (float(delta), bot_id, tenant_id))

    # ---- audit ---------------------------------------------------------------
    def audit(self, tenant_id, actor, action, detail=None):
        with self.connect() as conn:
            conn.execute("INSERT INTO audit_log (tenant_id, at, actor, action, detail) VALUES (?, ?, ?, ?, ?)",
                         (tenant_id, time.time(), actor, action, detail))

    def audit_entries(self, tenant_id, limit=50) -> list:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log WHERE tenant_id = ? ORDER BY id DESC LIMIT ?", (tenant_id, limit)).fetchall()
            return [dict(r) for r in rows]
