"""The engine: one BotRunner per enabled bot, all fed by one shared market-data cache.
A stopped bot that still holds a position keeps its runner until that position is settled
or exited; it opens nothing new.

    python -m tickwise.engine

Each pass (about once a second) the supervisor loads the enabled bots of its tenants,
starts runners for new ones, stops runners for disabled ones, and steps each runner.
A runner's failure is recorded on that bot and never affects another bot or tenant.

Hosted (TICKWISE_ENGINE_ISOLATION=tenant): a parent process runs one worker process for
each workspace that has a running bot, plus one market-data feed process (tickwise/feed.py).
A workspace's bots run in that workspace's process only, so a crash, a stall or a memory
problem in one workspace cannot touch another. Worker processes read prices from the feed's
file and never call Kalshi's public API themselves. The parent starts a process when a
workspace starts its first bot, stops it when the last bot stops, and restarts a dead one
with a growing delay. At most TICKWISE_ENGINE_MAX_TENANTS run at once; a workspace beyond
that waits, its bots say so, and the status page shows the engine as degraded.

Self-host (isolation "shared"): one process, or with TICKWISE_ENGINE_WORKERS > 1 a parent
that splits tenants between that many workers by a stable hash of the tenant id.
Every process writes a heartbeat row for /status.
"""
import logging
import multiprocessing
import os
import signal
import time
import zlib

from . import __version__

from . import alerts, risk
from .brokers import LiveBroker, OrderOutcomeUnknown, PaperBroker
from .config import config_errors, load_settings
from .crypto import SecretBox
from .db import Database
from .kalshi import KalshiError, KeyedClient, PublicClient
from .polymarket import PolymarketPublicClient, is_polymarket
from .feed import Feed, FeedStore, SharedMarketData
from .marketdata import MarketData
from .ratelimit import RateLimiter
from .rules import HoldClock, choose_side, entry_block, entry_price, exit_signal, parse_rule, watched

log = logging.getLogger("tickwise.engine")


class BotRunner:
    def __init__(self, ctx, tenant, bot, broker, closing_only=False):
        self.ctx, self.tenant, self.bot, self.broker = ctx, tenant, bot, broker
        self.closing_only = closing_only      # a stopped bot seeing its open position through
        self.rule = parse_rule(bot["rule"])
        self.clock = HoldClock()
        self.pending = None
        # Orders left open by a restart are settled first; a failure here (Kalshi unreachable)
        # raises, and the supervisor tries again instead of trading blind.
        self.entered_markets = set(broker.recover())
        self._fresh_markets = set()       # markets already checked against the database
        self.last_status = None
        self.last_status_at = 0.0

    def status(self, text, every=0.0):
        """Store the status when it changes. `every` spaces out statuses that carry a moving
        price, so a bot does not write to the database on each tick."""
        if text == self.last_status or (every and time.time() - self.last_status_at < every):
            return
        self.last_status, self.last_status_at = text, time.time()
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

        # 3. A new entry. A stopped bot is only here to see its open position through.
        if self.closing_only:
            return self.status("stopped: waiting for its open position to settle")
        poly = is_polymarket(self.bot["series_ticker"])
        active = md.trading_active(series_ticker=self.bot["series_ticker"]) if poly else md.trading_active()
        if not active:
            return self.status("waiting: Polymarket market data is unreachable" if poly
                               else "waiting: Kalshi trading is paused (maintenance or outage)")
        if not market:
            return self.status("waiting for the next market to open (none is open in this series right now)")
        if self._already_entered(market["ticker"]):
            return self.status(f"holding / already entered {market['ticker']}")
        side = choose_side(self.rule, quote)
        held = self.clock.update(market["ticker"], side, now)
        if side is None:
            seen = watched(self.rule, quote)
            if not seen:
                closing = market["close_ts"] - now <= self.rule.end_shield_seconds
                return self.status("waiting: this market is closing; the next one opens shortly" if closing
                                   else "waiting for a two-sided price in this market")
            return self.status(f"waiting: {seen[0].upper()} ask is ${seen[1]:.2f}, outside the band "
                               f"${self.rule.min_price:.2f} to ${self.rule.max_price:.2f}", every=10.0)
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
        try:
            self.pending = self.broker.buy(market, side, price, contracts, self.rule.order_type == "taker", self.rule.rest_seconds)
        except OrderOutcomeUnknown:
            return self._outcome_unknown(market, side, price, contracts)
        if self.pending is None:
            self.entered_markets.discard(market["ticker"])
            return self.status("order refused by the exchange; will retry")
        if isinstance(self.pending, tuple):          # taker order filled at once
            self.entered_markets.add(market["ticker"])
            self.pending = None
            self.alert("ENTRY FILLED", fields={"Market": market["ticker"], "Side": side.upper(),
                       "Contracts × price": f"{contracts:g} × ${price:.2f}"}, level="info")
        self.status(f"entered {market['ticker']} {side.upper()} at ${price:.2f}")

    def _already_entered(self, ticker) -> bool:
        """One entry per market, even across restarts: the database is asked once per market."""
        if ticker not in self._fresh_markets:
            if self.ctx.db.traded_market(self.tenant["id"], self.bot["id"], ticker):
                self.entered_markets.add(ticker)
            self._fresh_markets = {ticker}
        return ticker in self.entered_markets or bool(self.ctx.db.open_positions(self.tenant["id"], self.bot["id"]))

    def _outcome_unknown(self, market, side, price, contracts):
        """Kalshi gave no answer to an order: never send another for this market, and say so."""
        self.entered_markets.add(market["ticker"])
        self.alert("ORDER OUTCOME UNKNOWN", "Kalshi did not answer when an order was sent. It may or may not exist. "
                   "Check your open orders and positions on Kalshi. This bot will not enter this market again.",
                   fields={"Market": market["ticker"], "Side": side.upper(),
                           "Contracts × price": f"{contracts:g} × ${price:.2f}"}, level="danger")
        return self.status(f"order outcome unknown on {market['ticker']}: check Kalshi; no more entries in this market")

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
        if is_polymarket(bot.get("series_ticker")):
            return None, "Polymarket bots are paper-only (read-only public order books)"
        if not self.settings.live_possible:
            return None, "real-money trading is only available in a self-hosted Tickwise"
        if not self.settings.live_active:
            return None, "real-money trading is switched off on this platform"
        if not bot.get("live_confirmed_at"):
            return None, "live mode not confirmed"
        creds = self.db.kalshi_credentials(tenant["id"]) if self.settings.keys_allowed else None
        link = self.db.oauth_link(tenant["id"]) if self.settings.oauth_ready else None
        if (not creds or not creds.get("verified_at")) and not link:
            return None, "no verified Kalshi key"
        if creds and creds.get("verified_at"):
            # Keyed by the key's save time, so a replaced key is picked up on the next start.
            cache_key = (tenant["id"], creds["verified_at"])
            client = self._clients.get(cache_key)
            if client is None:
                for stale in [k for k in self._clients if k[0] == tenant["id"]]:
                    del self._clients[stale]
                client = KeyedClient(self.settings.kalshi_api_base, self.box.open(creds["key_id_sealed"]),
                                     self.box.open(creds["private_key_sealed"]), limiter=self.limiter, limiter_key=tenant["id"])
                self._clients[cache_key] = client
        else:
            cache_key = (tenant["id"], "oauth")
            client = self._clients.get(cache_key)
            if client is None:
                import httpx
                from .kalshi import BearerClient
                from .kalshi_oauth import linked_session, make_oauth
                session = linked_session(self.db, self.box, make_oauth(self.settings, httpx.Client(timeout=15)), tenant["id"])
                client = BearerClient(self.settings.kalshi_api_base, session, limiter=self.limiter, limiter_key=tenant["id"])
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
    def __init__(self, ctx, clock=time.time, shard=(0, 1), name="w0", only=None):
        self.ctx, self.clock = ctx, clock
        self.runners = {}
        self.shard, self.name = shard, name
        self.only = only                      # a tenant id: this process serves that workspace alone
        self.slow_steps = 0
        self.started_at = clock()
        self._last_beat = 0.0

    def mine(self, bot) -> bool:
        if self.only is not None:
            return bot["tenant_id"] == self.only
        index, workers = self.shard
        return workers <= 1 or shard_of(bot["tenant_id"], workers) == index

    def reconcile(self):
        wanted = {b["id"]: b for b in self.ctx.db.runnable_bots() if self.mine(b)}
        for bot_id in list(self.runners):
            runner = self.runners[bot_id]
            current = wanted.get(bot_id)
            if current is None or current["updated_at"] != runner.bot["updated_at"] or current["mode"] != runner.bot["mode"]:
                runner.stop()
                del self.runners[bot_id]
                if current is None:
                    self._mark_stopped(runner)
        for bot_id, bot in wanted.items():
            if bot_id in self.runners:
                continue
            tenant = self.ctx.db.tenant(bot["tenant_id"])
            broker, reason = self.ctx.broker_for(tenant, bot)
            if broker is None:
                self.ctx.db.set_bot_status(tenant["id"], bot_id, f"not trading: {reason}")
                continue
            try:
                self.runners[bot_id] = BotRunner(self.ctx, tenant, bot, broker, closing_only=not bot["enabled"])
            except (ValueError, TypeError) as exc:
                self.ctx.db.set_bot_status(tenant["id"], bot_id, f"not trading: invalid rule ({exc})"[:300])
            except Exception as exc:
                # Earlier orders could not be checked with the exchange: do not trade until they are.
                log.warning("bot %s not started: %s", bot_id, type(exc).__name__)
                self.ctx.db.set_bot_status(tenant["id"], bot_id,
                                           "not trading: could not check earlier orders with Kalshi; retrying")

    def _mark_stopped(self, runner):
        """A runner that is no longer needed: say so, unless the bot itself is gone."""
        try:
            if self.ctx.db.bot(runner.tenant["id"], runner.bot["id"]):
                self.ctx.db.set_bot_status(runner.tenant["id"], runner.bot["id"], "stopped")
        except Exception:
            log.debug("could not mark bot %s stopped", runner.bot["id"])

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


def build_context(settings, workers=1, feed_reader=False):
    errors = config_errors(settings)
    if errors:
        raise SystemExit("Tickwise will not start: " + "; ".join(errors))
    db = Database(settings.database_path)
    if settings.hosted:
        removed = db.purge_all_kalshi_credentials(keep_oauth=settings.oauth_trading_enabled)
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
    if feed_reader:
        md = SharedMarketData(FeedStore(feed_path(settings)))
    else:
        md = MarketData(
            PublicClient(settings.kalshi_api_base, limiter=limiter),
            polymarket_client=PolymarketPublicClient(
                settings.polymarket_gamma_base, settings.polymarket_clob_base, limiter=limiter),
        )
    return EngineContext(settings, db, box, md, limiter, alerts.Alerter(db, box))


def feed_path(settings):
    return settings.data_dir / "feed.db"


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


FEED = "feed"
AT_CAPACITY = "not trading: the service is at capacity and the operator has been alerted"


def run_tenant_worker(tenant_id, name):
    """Entry point of the process that serves one workspace."""
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s %(levelname)s {name} %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    ctx = build_context(load_settings(), feed_reader=True)
    Supervisor(ctx, name=name, only=tenant_id).run_forever()


def run_feed(interval=1.0):
    """Entry point of the market-data feed process."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s feed %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    settings = load_settings()
    ctx = build_context(settings)
    store = FeedStore(feed_path(settings))
    feed, started, last_prune = Feed(ctx.md, ctx.db, store), time.time(), 0.0
    while True:
        began = time.monotonic()
        series, _ = feed.step()
        now = time.time()
        if now - last_prune > 300:
            store.prune(now - 3600)
            last_prune = now
        ctx.db.heartbeat(FEED, pid=os.getpid(), started_at=started, bots=series, slow_steps=feed.errors,
                         kalshi_ok_at=ctx.md.status_ok_at, kalshi_trading=1 if ctx.md.trading_active() else 0,
                         version=__version__)
        time.sleep(max(0.0, interval - (time.monotonic() - began)))


class TenantParent:
    """One worker process per workspace with a running bot, and the market-data feed."""

    def __init__(self, settings, start_worker=None, start_feed=None, clock=time.time, sleep=time.sleep):
        self.settings, self.limit = settings, settings.engine_max_tenants
        self.start_worker = start_worker or self._spawn_worker
        self.start_feed = start_feed or self._spawn_feed
        self.clock, self.sleep = clock, sleep
        self.db = Database(settings.database_path)
        self.procs, self.slots = {}, {}           # tenant id -> process; tenant id -> slot number
        self.fails, self.next_try = {}, {}        # keyed by tenant id, or FEED
        self.feed, self.restarts, self.waiting = None, 0, set()

    @staticmethod
    def _spawn(target, args, name):
        proc = multiprocessing.get_context("spawn").Process(target=target, args=args, name=name)
        proc.daemon = True
        proc.start()
        return proc

    def _spawn_worker(self, tenant_id, name):
        return self._spawn(run_tenant_worker, (tenant_id, name), f"tickwise-{name}")

    def _spawn_feed(self):
        return self._spawn(run_feed, (), "tickwise-feed")

    def _failed(self, key, what, exitcode, now):
        count = self.fails.get(key, 0) + 1
        self.fails[key], self.restarts = count, self.restarts + 1
        self.next_try[key] = now + min(60.0, 2.0 ** min(count, 6))
        log.error("%s stopped (exit %s); restart %d in %.0fs", what, exitcode, count, self.next_try[key] - now)

    def _keep_feed(self, now):
        if self.feed is not None and self.feed.is_alive():
            return
        if self.feed is not None:
            self._failed(FEED, "market-data feed", self.feed.exitcode, now)
            self.feed = None
        if now >= self.next_try.get(FEED, 0):
            self.feed = self.start_feed()

    def _release(self, tenant_id):
        proc = self.procs.pop(tenant_id, None)
        if proc is not None and proc.is_alive():
            proc.terminate()
        slot = self.slots.pop(tenant_id, None)
        if slot is not None:
            self.db.forget_heartbeat(f"w{slot}")
        self.fails.pop(tenant_id, None)
        self.next_try.pop(tenant_id, None)

    def _say_waiting(self, bots):
        for tenant_id in sorted({b["tenant_id"] for b in bots} - set(self.slots)):
            if tenant_id not in self.waiting:
                log.error("engine at capacity (%d workspace processes): a workspace is waiting", self.limit)
            for bot in bots:
                if bot["tenant_id"] == tenant_id and bot.get("status_text") != AT_CAPACITY:
                    self.db.set_bot_status(tenant_id, bot["id"], AT_CAPACITY)
        self.waiting = {b["tenant_id"] for b in bots} - set(self.slots)

    def check(self):
        now = self.clock()
        self._keep_feed(now)
        bots = self.db.runnable_bots()
        wanted = sorted({b["tenant_id"] for b in bots})
        for tenant_id in [t for t in self.slots if t not in wanted]:
            self._release(tenant_id)
        for tenant_id in wanted:
            if tenant_id not in self.slots and len(self.slots) < self.limit:
                self.slots[tenant_id] = min(set(range(self.limit)) - set(self.slots.values()))
            if tenant_id not in self.slots:
                continue
            proc = self.procs.get(tenant_id)
            if proc is not None and proc.is_alive():
                continue
            if proc is not None:
                self._failed(tenant_id, f"workspace process w{self.slots[tenant_id]}", proc.exitcode, now)
                self.procs[tenant_id] = None
            if now >= self.next_try.get(tenant_id, 0):
                self.procs[tenant_id] = self.start_worker(tenant_id, f"w{self.slots[tenant_id]}")
        self._say_waiting(bots)
        self.db.heartbeat("parent", pid=os.getpid(), bots=len(wanted), restarts=self.restarts, version=__version__)

    def stop(self, *_):
        for proc in [self.feed, *self.procs.values()]:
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
    per_tenant = settings.engine_isolation == "tenant"
    log.info("engine started (%s, %s); real-money trading %s", settings.mode,
             "one process per workspace" if per_tenant else f"{workers} worker{'' if workers == 1 else 's'}",
             "ENABLED" if settings.live_active else "disabled")
    if per_tenant:
        log.info("at most %d workspace processes, plus a market-data feed", settings.engine_max_tenants)
        TenantParent(settings).run_forever()
    elif workers == 1:
        Supervisor(ctx).run_forever()
    else:
        Parent(settings, workers).run_forever()


if __name__ == "__main__":
    main()
