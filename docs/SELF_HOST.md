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

1. In Kalshi: Account → API keys → create a key. On the dashboard: **Kalshi → Connect key**,
   paste the key ID and private key. Tickwise reads your balance to verify it, then stores it
   encrypted.
2. In `data/.env` set `TICKWISE_LIVE_TRADING_ENABLED=true` and restart:
   `docker compose -f docker-compose.selfhost.yml restart`.
3. On the bot's page type `REAL MONEY` to switch it to live, then start it. Set the
   account-wide daily loss limit on the overview page first.

Switching off: set the flag back to `false` (nothing real trades), press **Emergency stop**, or
delete the key on the Kalshi page (live bots return to paper).

## Reaching the dashboard from elsewhere

The dashboard listens on 127.0.0.1 only. Do not publish port 8000 to the internet. To use it
from another device, use an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 you@machine`) or a private
network such as Tailscale. If you put it behind a public reverse proxy, use HTTPS and set
`TICKWISE_PUBLIC_URL=https://…` so cookies are marked secure.

## Updating

`git pull && docker compose -f docker-compose.selfhost.yml up -d --build`. Your data and
settings stay in `./data`.
