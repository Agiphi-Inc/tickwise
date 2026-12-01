# Architecture

Two modes share all of this code: **hosted** (multi-tenant, paper only, Slack sign-in, no Kalshi keys) and **selfhost** (one tenant `t_local`, password sign-in, webhook alerts, the owner's key and optional real money). `config.config_errors` refuses unsafe combinations at start-up.

```
Slack workspace ──/tickwise──▶ web (FastAPI) ──┐
                 ◀─alerts──── engine ───────────┤── SQLite (data/tickwise.db, WAL)
browser ──dashboard──▶ web ─────────────────────┘
engine ──public market data (shared)──▶ Kalshi
engine ──signed orders (tenant's own key)──▶ Kalshi
```

| Module | Role |
|---|---|
| `config.py` | Platform settings from the environment / `data/.env`. Nothing tenant-specific. |
| `crypto.py` | Fernet encryption of every tenant secret (Kalshi key, Slack token, webhook). |
| `db.py` | Storage. Every tenant read and write takes the tenant id; no cross-tenant query exists. |
| `auth.py` | Single-use sign-in links, sessions, CSRF tokens, Slack request signatures. |
| `web.py` | Landing page, Slack OAuth install and slash command, dashboard. |
| `rules.py` | Rule types and their pure evaluation (side, entry window, hold clock, price, exits). |
| `marketdata.py` | One shared cache of current markets, order books, results, fee types and exchange status. |
| `brokers.py` | `PaperBroker` (pessimistic fills on the real book) and `LiveBroker` (tenant's key). Same interface. |
| `risk.py` | Checks before every entry. Exits are never blocked. |
| `engine.py` | Supervisor: one `BotRunner` per enabled bot; a failing bot never affects another. |
| `ratelimit.py` | Token buckets per tenant (read, write, balance) and one shared bucket for public data. |

## Tenancy

A tenant is a Slack workspace (`team_id`). Installing the Slack app creates or updates the
tenant and stores the bot token and the alert webhook, encrypted. Dashboard access only comes
from a link issued by `/tickwise dashboard` inside that workspace, so a tenant id is never
taken from a URL or a form.

## Market data

Kalshi limits public data per server IP, so the engine reads each market's order book at
most once a second for all bots and tenants. Authenticated calls use the tenant's own key and
the tenant's own rate-limit buckets (Kalshi limits those per account).

## Paper fills

A resting bid fills only when the side's best bid later trades below it, or the ask comes down
to it; a taker order fills at the ask. Fees follow Kalshi's schedule for the series' fee type.
Queue position is not modelled, so paper results are an approximation.

## Known limits of this first version

- Hosted: one engine process per workspace with a running bot, plus one market-data feed
  process that is the only reader of Kalshi's public API (`tickwise/feed.py`, file
  `data/feed.db`). Workspace processes fail closed on prices older than 5 seconds. All of them
  share one container and its memory cap; a container per tenant is the next hardening step.
- Live P&L is computed from the engine's own records; reconciling against Kalshi's fills and
  settlements ledger is planned.
- After an engine restart, resting paper orders are not resumed (they are short-lived).
