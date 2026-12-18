# Self-hosting Tickwise (your own key, real money possible)

A self-hosted Tickwise is yours alone: one owner, one Kalshi account, on a machine you
control. Your Kalshi key never leaves it.

## 1. Install

Needs Docker (with Compose) and about 1 GB of free memory. A small always-on computer or
cloud VM is best, because bots only trade while the engine runs.

```
git clone <this repository> tickwise && cd tickwise
mkdir -p data
python3 scripts/new_secrets.py --selfhost > data/.env     # asks for an owner password (12+ characters)
chmod 600 data/.env && sudo chown -R 10001 data           # the container runs as user 10001
docker compose -f docker-compose.selfhost.yml up -d --build
```

Open http://127.0.0.1:8000 on that machine and sign in with your password.

**Back up `data/.env`.** It holds `TICKWISE_MASTER_KEY`; without it the stored Kalshi key and
webhook cannot be decrypted (you would just enter them again).

## 2. Connect Slack alerts (optional)

In Slack create an incoming webhook for a channel (Apps → Incoming WebHooks, or your own
Slack app → Incoming Webhooks). On the dashboard: **Slack → Connect Slack alerts**, paste the
URL. Tickwise posts a test message and saves the URL only if Slack accepts it.

## 3. Build and paper-test a bot

**New bot** → pick a series (for example `KXETH15M`) and a rule. It starts in paper mode with
a $1,000 paper balance. Let it run long enough to judge — hundreds of trades, not a handful.

## 4. Real money (only when you choose)

1. Connect Kalshi in either of two ways:
   - **API key:** In Kalshi: Account → API keys → create a key. On the dashboard: **Kalshi → Connect Kalshi**,
     paste the key ID and private key. Tickwise reads your balance to verify it, then stores it
     encrypted.
   - **OAuth account linking (when configured):** Add `KALSHI_OAUTH_CLIENT_ID`,
     `KALSHI_OAUTH_AUTHORIZE_URL`, `KALSHI_OAUTH_TOKEN_URL`, `KALSHI_OAUTH_REVOKE_URL` (and
     `TICKWISE_PUBLIC_URL=http://localhost:8000` if needed) to `data/.env`, then click
     **Link Kalshi** on `/app/kalshi` to sign in on Kalshi via PKCE.
2. In `data/.env` set `TICKWISE_LIVE_TRADING_ENABLED=true` and restart:
   `docker compose -f docker-compose.selfhost.yml restart`.
3. On the bot's page type `REAL MONEY` to switch it to live, then start it. Set the
   account-wide daily loss limit on the overview page first.

Switching off: set the flag back to `false` (nothing real trades), press **Emergency stop**, or
delete the key on the Kalshi page (live bots return to paper).

### Check the results against Kalshi

On the overview page choose **Check results against Kalshi**. It lists the last 30 days of
real-money trades market by market: what Tickwise recorded beside what Kalshi's settlement list
says, and marks anything that disagrees. It is read-only. Do this after your first few real
trades and from time to time after that. Markets a bot sold out of before settlement are listed
but not compared, and markets you traded yourself in the same account show as "not from Tickwise".

### What Tickwise does when things go wrong

- **Kalshi does not answer when an order is sent.** The order may or may not exist. Tickwise
  marks it "unknown", sends an alert, and does not enter that market again. Look at your open
  orders and positions on Kalshi.
- **The engine restarts while a bid is resting.** On start-up it asks Kalshi about every order it
  was still waiting on, cancels what is still resting, and records what filled. If Kalshi cannot
  be reached, the bot does not trade until it can.
- **An exit only partly fills.** The sold part is booked and the rest stays open and is tried again.
- A bot enters each market at most once, including across restarts.

### Signing in and out

Signing out ends every session, on every browser. Changing the owner password does the same.
After many wrong passwords, every further try has to wait, whatever address it comes from.
If the overview page says your settings file can be read by other users, run
`chmod 600 data/.env`: that file holds the key that decrypts your Kalshi key.

## Reaching the dashboard from elsewhere

The dashboard listens on 127.0.0.1 only. Do not publish port 8000 to the internet. To use it
from another device, use an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 you@machine`) or a private
network such as Tailscale. If you put it behind a public reverse proxy, use HTTPS and set
`TICKWISE_PUBLIC_URL=https://…` so cookies are marked secure.

## Updating

`git pull && docker compose -f docker-compose.selfhost.yml up -d --build`. Your data and
settings stay in `./data`.
