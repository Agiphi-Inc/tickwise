# Tickwise (self-host edition)

Build and test automated trading rules for [Kalshi](https://kalshi.com), on your own machine,
with your own Kalshi key. Bots are configurable rules, not code. Every bot can be proven in
paper mode against Kalshi's real order book, with a paper **shadow** running beside it, before
any real money is involved.

This is the open-source edition of Tickwise by Agiphi, Inc., licensed under the
[GNU AGPL v3](LICENSE) — free forever when you run it yourself. Want to test a rule on paper
without Docker, or prefer managed Kalshi OAuth 2.0 hosting once your rule proves itself? Start
free at https://tickwise.agiphi.com (optional hosting plans live inside the app and Slack only
when needed). Prefer to self-host without configuring Docker yourself? We also offer a one-time
setup fee via https://tickwise.agiphi.com/support or `contact@agiphi.com`.

Related open-source research: [Agiphi Prediction Market Research](https://github.com/Agiphi-Inc/prediction-market-research).

## What a bot can do

- **Rule `price_band`**: buy the favourite, the underdog, YES or NO when its ask is inside a
  band, optionally only after it has stayed there N seconds, inside an entry window; resting
  (post-only, maker) or taker entry; hold to settlement or exit on take-profit, stop-loss or
  time. No user code runs anywhere.
- **Risk controls**: per-bot daily loss limit, account-wide daily loss limit, a lot-size cap,
  an emergency stop, and no entries while Kalshi trading is paused for maintenance.
- **Multi-venue paper testing**: test any Kalshi binary series (e.g. `KXBTC15M`, `KXHIGHNY`)
  or read-only [Polymarket](https://polymarket.com) public CLOB order book prefixed with `POLY:`
  (e.g. `POLY:btc-up-or-down-15m`) with venue-accurate fee math and settlement detection. Live order
  execution is supported for Kalshi only.
- **Kalshi-friendly**: shared market data, rate limits respected, post-only orders by default.
- **Alerts** to a Slack channel through an incoming webhook.

Real-money trading is off unless you switch it on, and then only per bot after typing a
confirmation. Your Kalshi key is verified, stored encrypted on your machine and never leaves it.

## Run it

Needs Docker with Compose. Full guide: [docs/SELF_HOST.md](docs/SELF_HOST.md).

```
git clone https://github.com/Agiphi-Inc/tickwise && cd tickwise
mkdir -p data
python3 scripts/new_secrets.py --selfhost > data/.env     # asks for an owner password
chmod 600 data/.env && sudo chown -R 10001 data
docker compose -f docker-compose.selfhost.yml up -d --build
```

Then open http://127.0.0.1:8000 on that machine.

## Develop

```
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
mkdir -p data && python3 scripts/new_secrets.py --selfhost > data/.env
python -m unittest discover -s tests          # no network needed
uvicorn tickwise.web:app --reload             # http://localhost:8000
python -m tickwise.engine                     # in a second terminal
```

Some tests cover the hosted service and are skipped in this edition.
Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Security design: [docs/SECURITY.md](docs/SECURITY.md).
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Reporting a vulnerability: [SECURITY.md](SECURITY.md).

## Licence

AGPL-3.0-only. If you run a modified Tickwise for other people over a network, the AGPL
requires you to offer them your modified source. Organisations that cannot do that can buy a
commercial licence from Agiphi, Inc. (contact@agiphi.com). See [NOTICE](NOTICE) for trademarks.

## Risk

Trading involves risk, including the loss of everything put into a position. Past results in
paper mode do not predict real results. Tickwise is software, not investment advice, and is
provided without warranty. You are responsible for your trading and for following Kalshi's
terms. Tickwise is not affiliated with Kalshi.
