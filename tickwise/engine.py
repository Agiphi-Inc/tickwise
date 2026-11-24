"""The engine: one BotRunner per enabled bot, all fed by one shared market-data cache.

    python -m tickwise.engine

Each pass (about once a second) the supervisor loads the enabled bots of its tenants,
starts runners for new ones, stops runners for disabled ones, and steps each runner.
A runner's failure is recorded on that bot and never affects another bot or tenant.

With TICKWISE_ENGINE_WORKERS > 1 (the hosted default is 2) a parent process runs that
many worker processes and splits tenants between them by a stable hash of the tenant id,
so a worker that crashes or stalls affects only its own share. The parent restarts dead
workers with a growing delay. Every process writes a heartbeat row for /status.
"""
import logging
import multiprocessing
import os
import signal
import time
import zlib

from . import __version__

from . import alerts, risk
from .brokers import LiveBroker, PaperBroker
from .config import config_errors, load_settings
from .crypto import SecretBox
from .db import Database
from .kalshi import KalshiError, KeyedClient, PublicClient
from .marketdata import MarketData
from .ratelimit import RateLimiter
from .rules import HoldClock, choose_side, entry_block, entry_price, exit_signal, parse_rule

log = logging.getLogger("tickwise.engine")


class BotRunner:
    def __init__(self, ctx, tenant, bot, broker):
        self.ctx, self.tenant, self.bot, self.broker = ctx, tenant, bot, broker
        self.rule = parse_rule(bot["rule"])
        self.clock = HoldClock()
        self.pending = None
        self.entered_markets = set()
        self.last_status = None

    def status(self, text):
        if text != self.last_status:
            self.last_status = text
            self.ctx.db.set_bot_status(self.tenant["id"], self.bot["id"], text)

    def alert(self, title, message="", fields=None, level="info"):
        self.ctx.alerter.send(self.tenant["id"], alerts.build(title, message, fields, level, self.bot))

    def step(self, now):
        db, md = self.ctx.db, self.ctx.md
        tenant_id, bot_id = self.tenant["id"], self.bot["id"]
        market = md.current_market(self.bot["series_ticker"])
        quote = md.quote(market["ticker"]) if market else {}

        # 1. Positions: settle finished markets; apply exits on the current one.
        for position in db.open_positions(tenant_id, bot_id):
            result = md.result(position["market_ticker"])
            if result:
                pnl = self.broker.settle(position, result)
                self.alert(f"SETTLED — {'WON' if result == position['side'] else 'LOST'}",
                           fields={"Market": position["market_ticker"], "Side": position["side"].upper(),
                                   "Entry": f"${position['entry_price']:.2f}", "Result": f"{pnl:+.2f} USD"},
                           level="good" if pnl > 0 else "danger")
                continue
            if market and position["market_ticker"] == market["ticker"]:
                reason = exit_signal(self.rule, position, quote.get(f"{position['side']}_bid"), market["close_ts"] - now)
                if reason:
                    pnl = self.broker.sell(position, quote[f"{position['side']}_bid"], reason)
                    if pnl is not None:
                        self.alert(f"POSITION CLOSED — {reason.upper()}", fields={"Market": position["market_ticker"],
                                   "Result": f"{pnl:+.2f} USD"}, level="good" if pnl > 0 else "danger")

        # 2. A resting entry order.
        if self.pending:
            state, position_id = self.broker.poll(self.pending, quote if market and self.pending.market["ticker"] == market["ticker"] else {})
            if state == "filled":
                self.alert("ENTRY FILLED", fields={"Market": self.pending.market["ticker"], "Side": self.pending.side.upper(),
                           "Contracts × price": f"{self.pending.contracts:g} × ${self.pending.price:.2f}"}, level="info")
                self.entered_markets.add(self.pending.market["ticker"])
                self.pending = None
            elif state == "expired":
                self.pending = None
            else:
                return self.status(f"bid resting on {self.pending.market['ticker']} at ${self.pending.price:.2f}")

        # 3. A new entry.
        if not md.trading_active():
            return self.status("waiting: Kalshi trading is paused (maintenance or outage)")
        if not market:
            return self.status("no open market in this series")
        if market["ticker"] in self.entered_markets or db.open_positions(tenant_id, bot_id):
            return self.status(f"holding / already entered {market['ticker']}")
        side = choose_side(self.rule, quote)
        held = self.clock.update(market["ticker"], side, now)
        if side is None:
            return self.status("waiting: no side inside the band")
        block = entry_block(self.rule, quote, market["close_ts"] - now, now - (market["open_ts"] or now))
        if block:
            return self.status(f"waiting: {block}")
        if held < self.rule.hold_seconds:
            return self.status(f"waiting: {side.upper()} in the band for {int(held)}s of {self.rule.hold_seconds}s")
        price = entry_price(self.rule, side, quote)
        if price is None:
            return self.status("waiting: no usable price")
        contracts = min(self.rule.contracts, self.ctx.settings.max_lot_size)
        tenant = db.tenant(tenant_id) or self.tenant
        bot = db.bot(tenant_id, bot_id) or self.bot
        blocked = risk.entry_block(db, self.ctx.settings, tenant, bot, self.rule, price * contracts, self.broker.cash(), now)
        if blocked:
            return self.status(f"blocked: {blocked}")
        self.pending = self.broker.buy(market, side, price, contracts, self.rule.order_type == "taker", self.rule.rest_seconds)
        if self.pending is None:
            self.entered_markets.discard(market["ticker"])
            return self.status("order refused by the exchange; will retry")
        if isinstance(self.pending, tuple):          # taker order filled at once
            self.entered_markets.add(market["ticker"])
            self.pending = None
            self.alert("ENTRY FILLED", fields={"Market": market["ticker"], "Side": side.upper(),
                       "Contracts × price": f"{contracts:g} × ${price:.2f}"}, level="info")
        self.status(f"entered {market['ticker']} {side.upper()} at ${price:.2f}")

    def stop(self):
        if self.pending:
            try:
                self.broker.cancel(self.pending)
            finally:
                self.pending = None


class EngineContext:
    def __init__(self, settings, db, box, md, limiter, alerter):
        self.settings, self.db, self.box, self.md, self.limiter, self.alerter = settings, db, box, md, limiter, alerter
        self._clients = {}

    def broker_for(self, tenant, bot):
        """The broker for a bot, or (None, reason) when it must not trade."""
        if bot["mode"] == "paper":
            return PaperBroker(self.db, self.md, tenant["id"], bot), None
        if not self.settings.keys_allowed:
            return None, "real-money trading is only available in a self-hosted Tickwise"
        if not self.settings.live_trading_enabled:
            return None, "real-money trading is switched off on this platform"
        if not bot.get("live_confirmed_at"):
            return None, "live mode not confirmed"
        creds = self.db.kalshi_credentials(tenant["id"])
        if not creds or not creds.get("verified_at"):
            return None, "no verified Kalshi key"
        # Keyed by the key's save time, so a replaced key is picked up on the next start.
        cache_key = (tenant["id"], creds["verified_at"])
        client = self._clients.get(cache_key)
        if client is None:
            for stale in [k for k in self._clients if k[0] == tenant["id"]]:
                del self._clients[stale]
            client = KeyedClient(self.settings.kalshi_api_base, self.box.open(creds["key_id_sealed"]),
                                 self.box.open(creds["private_key_sealed"]), limiter=self.limiter, limiter_key=tenant["id"])
            self._clients[cache_key] = client
        return LiveBroker(self.db, self.md, tenant["id"], bot, client), None

    def forget_client(self, tenant_id):
        for key in [k for k in self._clients if k[0] == tenant_id]:
            del self._clients[key]


SLOW_STEP_SECONDS = 5.0
HEARTBEAT_EVERY = 5.0


def shard_of(tenant_id: str, workers: int) -> int:
    """Stable worker index for a tenant (the same in every process and across restarts)."""
    return zlib.crc32(tenant_id.encode()) % max(1, workers)


class Supervisor:
    def __init__(self, ctx, clock=time.time, shard=(0, 1), name="w0"):
        self.ctx, self.clock = ctx, clock
        self.runners = {}
        self.shard, self.name = shard, name
        self.slow_steps = 0
        self.started_at = clock()
        self._last_beat = 0.0

    def mine(self, bot) -> bool:
        index, workers = self.shard
        return workers <= 1 or shard_of(bot["tenant_id"], workers) == index

    def reconcile(self):
        wanted = {b["id"]: b for b in self.ctx.db.enabled_bots() if self.mine(b)}
        for bot_id in list(self.runners):
            runner = self.runners[bot_id]
            current = wanted.get(bot_id)
            if current is None or current["updated_at"] != runner.bot["updated_at"] or current["mode"] != runner.bot["mode"]:
                runner.stop()
                del self.runners[bot_id]
        for bot_id, bot in wanted.items():
            if bot_id in self.runners:
                continue
            tenant = self.ctx.db.tenant(bot["tenant_id"])
            broker, reason = self.ctx.broker_for(tenant, bot)
            if broker is None:
                self.ctx.db.set_bot_status(tenant["id"], bot_id, f"not trading: {reason}")
                continue
            try:
                self.runners[bot_id] = BotRunner(self.ctx, tenant, bot, broker)
            except Exception as exc:
                self.ctx.db.set_bot_status(tenant["id"], bot_id, f"not trading: invalid rule ({exc})"[:300])

    def step(self):
        self.reconcile()
        now = self.clock()
        for bot_id, runner in list(self.runners.items()):
            began = time.monotonic()
            try:
                runner.step(now)
            except KalshiError as exc:
                runner.status(f"exchange error, retrying: {exc.code}")
            except Exception as exc:
                log.exception("bot %s failed", bot_id)
                runner.status(f"error, retrying: {type(exc).__name__}")
            took = time.monotonic() - began
            if took > SLOW_STEP_SECONDS:
                self.slow_steps += 1
                log.warning("bot %s step took %.1fs", bot_id, took)
        self.beat()

    def beat(self, force=False):
        now = self.clock()
        if not force and now - self._last_beat < HEARTBEAT_EVERY:
            return
        self._last_beat = now
        md = self.ctx.md
        try:
            trading = md.trading_active()
        except Exception:
            trading = False
        self.ctx.db.heartbeat(self.name, pid=os.getpid(), started_at=self.started_at, bots=len(self.runners),
                              slow_steps=self.slow_steps, kalshi_ok_at=getattr(md, "status_ok_at", None),
                              kalshi_trading=1 if trading else 0, version=__version__)

    def run_forever(self, interval=1.0):
        self.beat(force=True)
        while True:
            started = time.monotonic()
            self.step()
            time.sleep(max(0.0, interval - (time.monotonic() - started)))


def build_context(settings, workers=1):
    errors = config_errors(settings)
    if errors:
        raise SystemExit("Tickwise will not start: " + "; ".join(errors))
    db = Database(settings.database_path)
    if settings.hosted:
        removed = db.purge_all_kalshi_credentials()
        if removed:
            log.warning("hosted mode: removed %d stored Kalshi key(s); live bots were returned to paper", removed)
    else:
        db.ensure_local_tenant()
    box = SecretBox(settings.master_key)
    # Kalshi limits public market data per server IP: the workers share that budget.
    from .ratelimit import DEFAULT_BUCKETS
    buckets = dict(DEFAULT_BUCKETS)
    rate, capacity = buckets["public"]
    share = settings.public_budget / workers
    buckets["public"] = (rate * share, capacity * share)
    limiter = RateLimiter(buckets)
    md = MarketData(PublicClient(settings.kalshi_api_base, limiter=limiter))
    return EngineContext(settings, db, box, md, limiter, alerts.Alerter(db, box))


def run_worker(index, workers):
    """Entry point of one worker process."""
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s %(levelname)s w{index} %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    settings = load_settings()
    ctx = build_context(settings, workers=workers)
    Supervisor(ctx, shard=(index, workers), name=f"w{index}").run_forever()


class Parent:
    """Keeps `workers` worker processes alive and reports its own heartbeat."""

    def __init__(self, settings, workers, start=None, clock=time.time, sleep=time.sleep):
        self.settings, self.workers = settings, workers
        self.start = start or self._spawn
        self.clock, self.sleep = clock, sleep
        self.procs, self.restarts, self.next_try = {}, {}, {}
        self.db = Database(settings.database_path)

    @staticmethod
    def _spawn(index, workers):
        proc = multiprocessing.get_context("spawn").Process(target=run_worker, args=(index, workers), name=f"tickwise-w{index}")
        proc.daemon = True
        proc.start()
        return proc

    def check(self):
        now = self.clock()
        for index in range(self.workers):
            proc = self.procs.get(index)
            if proc is not None and proc.is_alive():
                continue
            if proc is not None:
                count = self.restarts.get(index, 0) + 1
                self.restarts[index] = count
                self.next_try[index] = now + min(60.0, 2.0 ** min(count, 6))
                log.error("worker w%d stopped (exit %s); restart %d in %.0fs", index, proc.exitcode, count,
                          self.next_try[index] - now)
                self.procs[index] = None
            if now >= self.next_try.get(index, 0):
                self.procs[index] = self.start(index, self.workers)
        self.db.heartbeat("parent", pid=os.getpid(), bots=self.workers,
                          restarts=sum(self.restarts.values()), version=__version__)

    def stop(self, *_):
        for proc in self.procs.values():
            if proc is not None and proc.is_alive():
                proc.terminate()
        raise SystemExit(0)

    def run_forever(self, interval=2.0):
        signal.signal(signal.SIGTERM, self.stop)
        while True:
            self.check()
            self.sleep(interval)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    workers = settings.engine_workers
    ctx = build_context(settings, workers=workers)   # checks settings and purges keys once
    ctx.db.clear_heartbeats()
    log.info("engine started (%s, %d worker%s); real-money trading %s", settings.mode, workers,
             "" if workers == 1 else "s",
             "ENABLED" if settings.live_trading_enabled and settings.keys_allowed else "disabled")
    if workers == 1:
        Supervisor(ctx).run_forever()
    else:
        Parent(settings, workers).run_forever()


if __name__ == "__main__":
    main()
